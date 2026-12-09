"""Real BIFF8 date-formatted doubles retain invalid serials without losing rows."""
import base64
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
import struct
import tempfile
import unittest
from unittest.mock import patch
import zlib

import xlrd

from leitor_dados import acervo_legacy as legacy
from leitor_dados.acervo_import import import_archive
from leitor_dados.acervo_isolation import isolated_source
from leitor_dados.acervo_types import AcervoReadError


# Generated once with xlwt: one sheet, a text column, and three genuine BIFF8
# NUMBER records using the same date format. No writer is needed to run tests.
_DATED_XLS = (
    "eJztmE1IVFEUx3/3zXvOm9BxZtRIIxmkrExBaxOCjoXlSrE2NRWUHwOGOROjELXJMpdB0KpoI2jQxmrTB7WoXYvAqEUQBFpQi1ZRQQv1xT3zXjhpoBCG8v4Pzrn3f++597z7zv1499VUdHrsfsUMf6CZAPNOiIIFnAJCXiYC847j6KSnbcDxsaYQsiNQYPGk6GVQf0P9vWcwuGc+xwA+ACc4S0cmnYqvIvaLD11K+9CkDBS3MAhTLl7FRPaILBF5V2o+FdkizFWRTcSYVseYSnTU7HWj+KhRJWVhdLsPxeadMA2U8UJH8cVrOthRWOzLnu46s8YKKs1CxglCWyqdyur8JiYogWQymaxrb69rbY339TUODDQODk5TSgHj/HDi8N2b3s/iPr+6vCIOP/P54F94m4lF/HXDhGGcUzJbRimizNQlFq1dQ6nBWbZiAZozoSfTmzLhXF8qbUJ9fX1DTu3eoBd5WRQieYtCkUyWQgx6KZZ0VKZMBJvZO19ft3d3Jk4KMywbQW672KadwuGStijECEuJ+CV1a0TuEnlZWt0s6QqRpVhaV3eWuYmDI1LnipRWY7NH8CaxfUF6BzajXw49qhz9mNiJzWTbzIXSybeJMaoI0YuSZ4RaVatu3tB4nPC0cpeW9yLLFy0zthFxfZcdD1Qxc+gxg6jIXE6PjnLrqyXqay43fgEjLP7E+Hz7+LeRLZ9atI2xhI2RZ2MssgksYaO5qEhtE8izaTZiPNDN0eJFEbjv4sOHDx8+fPjw4WOdInc4RY6I+lhuucf9oHuvM+c4jtY+1icOkyHDEHEOkGaILOdXFD8bsZTXltxBLAPefaHGETJk6adb/Ohfafjq37Xf/Wss2zD3H8c/wIr7X/j+/7v/X3P94Xs="
)
_SERIAL = 45292.123456789


def dated_xls(values, *, datemode=0):
    """Replace double payloads, leaving genuine record headers/XFs untouched."""
    data = bytearray(zlib.decompress(base64.b64decode(_DATED_XLS)))
    token = struct.pack("<d", _SERIAL)
    offsets, start = [], 0
    while True:
        offset = data.find(token, start)
        if offset < 0:
            break
        offsets.append(offset)
        start = offset + 8
    if len(offsets) != 3 or len(values) != 3:
        raise AssertionError("The fictitious BIFF fixture must contain three date doubles")
    for row, (offset, value) in enumerate(zip(offsets, values), start=1):
        record, size, source_row, column, _ = struct.unpack_from("<5H", data, offset - 10)
        if (record, size, source_row, column) != (0x0203, 14, row, 1):
            raise AssertionError("The replaced bytes must belong to a BIFF8 NUMBER date cell")
        struct.pack_into("<d", data, offset, value)
    if datemode:
        marker = struct.pack("<3H", 0x0022, 2, 0)
        if data.count(marker) != 1 or datemode != 1:
            raise AssertionError("The fictitious workbook needs one valid DATEMODE record")
        struct.pack_into("<H", data, data.index(marker) + 4, datemode)
    return bytes(data)


class AcervoXlsDateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source = self.root / "fictional-dates.xls"

    def write_source(self, values):
        self.source.write_bytes(dated_xls(values))
        return self.source.read_bytes()

    def records(self, checkpoint=None, *, isolated=False):
        generator = (isolated_source(self.source, kind="xls", checkpoint=checkpoint) if isolated
                     else legacy.iter_legacy(self.source, kind="xls", checkpoint=checkpoint))
        with closing(generator):
            return list(generator)

    def test_real_date_cells_reproduce_third_party_overflow_with_valid_workbook(self):
        original = self.write_source((1e20, 1e20, _SERIAL))
        workbook = xlrd.open_workbook(str(self.source))
        try:
            cell = workbook.sheet_by_index(0).cell(1, 1)
            self.assertEqual(cell.ctype, xlrd.XL_CELL_DATE)
            self.assertEqual(cell.value, 1e20)
            with self.assertRaises(OverflowError):
                xlrd.xldate.xldate_as_datetime(cell.value, workbook.datemode)
        finally:
            workbook.release_resources()
        self.assertEqual(self.source.read_bytes(), original)

    def test_huge_finite_dates_preserve_raw_serial_duplicates_mode_and_all_rows(self):
        original = self.write_source((1e20, 1e20, _SERIAL))
        records = self.records()
        self.assertEqual([record.tipo for record in records], ["xls", "xls", "xls", "controle"])
        self.assertEqual(records[0].dados, records[1].dados)
        self.assertEqual(records[0].dados["code"], "0001")
        self.assertEqual(records[0].dados["when"], {
            "$excel_serial": 1e20, "$excel_datemode": 0,
            "$excel_date_unparsed": "serial_out_of_range", "$excel_date_error": "OverflowError"})
        self.assertEqual(records[2].dados["when"], {
            "$excel_serial": _SERIAL, "$datetime": "2024-01-01T02:57:46.667000"})
        self.assertTrue(records[-1].checkpoint["done"])
        self.assertEqual(self.source.read_bytes(), original)

    def test_negative_out_of_range_is_preserved_but_accepted_negative_date_is_unchanged(self):
        self.write_source((-1e20, -1.0, 45292.0))
        records = self.records()
        self.assertEqual(records[0].dados["when"]["$excel_serial"], -1e20)
        self.assertEqual(records[0].dados["when"]["$excel_date_unparsed"], "serial_out_of_range")
        self.assertEqual(records[1].dados["when"], {"$excel_serial": -1.0, "$datetime": "1899-12-30T00:00:00"})
        self.assertEqual(records[2].dados["when"], {"$excel_serial": 45292.0, "$datetime": "2024-01-01T00:00:00"})

    def test_nonfinite_date_serials_are_loss_aware_json_values_not_worker_nan(self):
        original = self.write_source((math.nan, math.inf, -math.inf))
        records = self.records()
        for record, tagged in zip(records, ("nan", "inf", "-inf")):
            value = record.dados["when"]
            self.assertEqual(value["$excel_serial"], {"$float": tagged})
            self.assertEqual(value["$excel_datemode"], 0)
            self.assertEqual(value["$excel_date_unparsed"], "non_finite_serial")
            json.dumps(record.dados, allow_nan=False)
        self.assertEqual(self.source.read_bytes(), original)

    def test_unparsed_dates_retain_the_real_workbook_1904_datemode(self):
        original = dated_xls((1e20, 1e20, 1e20), datemode=1)
        self.source.write_bytes(original)
        records = self.records()
        self.assertEqual([record.dados["when"]["$excel_datemode"] for record in records[:-1]], [1, 1, 1])
        self.assertEqual(self.source.read_bytes(), original)

    def test_raw_date_checkpoint_resumes_exactly_without_repeating_duplicate(self):
        original = self.write_source((1e20, 1e20, _SERIAL))
        records = self.records()
        resumed = self.records(records[0].checkpoint)
        self.assertEqual(resumed, records[1:])
        self.assertEqual(self.source.read_bytes(), original)

    def test_real_isolated_worker_transports_unparsed_and_nonfinite_dates(self):
        original = self.write_source((1e20, math.nan, _SERIAL))
        records = self.records(isolated=True)
        self.assertEqual(len(records), 4)
        self.assertEqual(records[0].dados["when"]["$excel_serial"], 1e20)
        self.assertEqual(records[1].dados["when"]["$excel_serial"], {"$float": "nan"})
        self.assertTrue(records[-1].checkpoint["done"])
        self.assertEqual(self.records(records[0].checkpoint, isolated=True), records[1:])
        self.assertEqual(self.source.read_bytes(), original)

    def test_import_commit_resume_and_salvos_keep_every_date_row_and_original_file(self):
        folder = self.root / "archive"
        folder.mkdir()
        path = folder / "fictional.xls"
        original = dated_xls((1e20, 1e20, math.nan))
        path.write_bytes(original)

        def interrupt(event):
            if event["stage"] == "rows_committed" and event["total_rows"] == 1:
                raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            import_archive(folder, batch_size=1, cache_mib=16, progress=interrupt)
        self.assertEqual(path.read_bytes(), original)
        result = import_archive(folder, batch_size=1, cache_mib=16)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["rows"], 3)
        with closing(sqlite3.connect(result["database"])) as database:
            rows = database.execute("SELECT id,dados FROM registros ORDER BY id").fetchall()
        self.assertEqual([row[0] for row in rows], [1, 2, 3])
        self.assertEqual(json.loads(rows[0][1]), json.loads(rows[1][1]))
        self.assertEqual(json.loads(rows[2][1])["when"]["$excel_serial"], {"$float": "nan"})
        self.assertEqual((folder / "SALVOS/fictional.xls").read_bytes(), original)
        again = import_archive(folder, batch_size=1, cache_mib=16)
        self.assertEqual(again["rows"], 3)

    def test_other_read_failures_and_finite_value_errors_still_block_completion(self):
        original = self.write_source((_SERIAL, _SERIAL, _SERIAL))
        with patch.object(xlrd.xldate, "xldate_as_datetime", side_effect=ValueError("unrelated")), self.assertRaises(AcervoReadError):
            self.records()
        with patch.object(xlrd, "open_workbook", side_effect=OverflowError("unrelated")), self.assertRaises(AcervoReadError):
            self.records()
        self.assertEqual(self.source.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
