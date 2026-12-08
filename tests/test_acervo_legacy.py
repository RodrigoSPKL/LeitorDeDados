"""Fictitious DBF/XLS values and bounded readonly MDB subprocess exports."""
import base64
import io
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zlib

from leitor_dados import acervo_legacy as legacy
from leitor_dados.acervo_types import AcervoReadError


# A small workbook generated with xlwt; the writer is not a runtime dependency.
_XLS = (
    "eJztmE1oVEkQx3/d897MmzhJZrJRMMuGQfBbIerFi46RZL3sSPSikQV9TsbdkMlMyI6IHnb9Gm+C4GkXL4IevOiuBz/Qg+LFg6DoQRAWEj16EhQ8qE+qZiYmmoABjYy8/4PqrurXVd1d1dVNP7ifGjv7X8c4H2EjEd4FcaKTZAaI15kkvAuCQKr10gOCEA2FuJeEqMuN5nsx8aH4exzLv85tLPAU+JURtpaK+fQcYrOOwTcyhg0misES4QyWFhbqyNqU5pT+oPSS/n1T6SaVnFS6gTbGzC7uZ7auWF+L5J12kba1YDFc1T5PVLKG+dyVSP7rlAQ8Bpfu0UG/0GANnU6Cc8RgS76YHxW+lfM0QX9/f//qbHZ1T88Y7UQ5x6sgDS/rO/tWOpTPrdyQhtdT5bEZ5B7nP5Gftg4cJthjJJgrJBhypMUh6w8WK6Q4oXk8Ts/+kcJgzi/nKzTTIQkbl97hkfLBN+wiAczTfuRKA3kHiv6wFAd+zxcd2Ffwf2uCnF/I7S/45fyAC11dXWvWxqB3Z3e275femmSdA3/4w3kD3QY2N4l1TTXJKammWbdfAssArVpP6SZM4vHmwouH2b19md0qOazHS/UQWizzJeCI9EhgW7RFp4wLrNAeK5UeVa0/ar1DaTuulEv65tcqPx/Tf45r6xI81ikeZZZOqi/Do/J827XOyrPMcjwubhk/1H7xceYsi4gzgNHvGKvMKvPP34LrmXppasnqf6ULP0lcnk3Wxq7nKJhW3spWBVJKq5ysjpngbG2tqlyEFJEJziGl6yGazTSaRZbStapyoln88acVztLG5TsW13oY1WyI8hNG9YoVOeirCmN0GjotETElTeYjUyJLSR5io23jioyYTfXYBeYiNOwEbdTQsNOGhjclNLxJDrfTOjw+xeFNdZ/w9XzCjD75gEbzycxrFiJEiBAhQjQGqncFuT5WL9Bu7aSP1d513gZBIGWI7xPbKVGiTJpeipQZ5eCs4mcBrqnr0veHz0D9vVCwgxKjDLFXxzE02/CVm9qEfcFnd6xeq/kCmLX9yfP/1vbfA0/YQ2Y="
)


def dbf_bytes(fields, rows, *, version=3, driver=3):
    header_size, record_size = 33 + 32 * len(fields), 1 + sum(field[2] for field in fields)
    header = bytearray(32)
    header[:4] = bytes((version, 126, 12, 8))
    struct.pack_into("<IHH", header, 4, len(rows), header_size, record_size)
    header[29] = driver
    descriptors = []
    for name, kind, width, decimals in fields:
        descriptor = bytearray(32)
        descriptor[:len(name)] = name.encode("ascii")
        descriptor[11] = ord(kind)
        descriptor[16:18] = bytes((width, decimals))
        descriptors.append(descriptor)
    data = bytearray(header + b"".join(descriptors) + b"\r")
    for deleted, values in rows:
        data += b"*" if deleted else b" "
        for field, value in zip(fields, values):
            raw = value if isinstance(value, bytes) else value.encode("cp1252")
            data += raw.ljust(field[2], b" ")
    return bytes(data + b"\x1a")


class FakeProcess:
    def __init__(self, output, *, code=0, diagnostics=b"", **options):
        self.stdout = io.BytesIO(output)
        self.returncode = None
        self.final_code = code
        options["stderr"].write(diagnostics)

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.returncode = self.final_code
        return self.returncode

    def terminate(self):
        self.returncode = -15

    def kill(self):
        self.returncode = -9


class AcervoLegacyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def records(self, path, kind, **options):
        return list(legacy.iter_legacy(path, kind=kind, **options))

    def dbf(self, *, duplicate=False):
        fields = [("CODE", "C", 6, 0), ("VALUE" if not duplicate else "CODE", "N", 20, 6)]
        rows = [(False, ["000012", "123456789.123456"]), (True, ["000012", "123456789.123456"]),
                (False, ["CAFE", "0.000001"])]
        path = self.root / "fictional.dbf"
        path.write_bytes(dbf_bytes(fields, rows))
        return path

    def test_dbf_preserves_duplicates_deleted_rows_decimal_precision_and_direct_resume(self):
        path = self.dbf()
        original = path.read_bytes()
        records = self.records(path, "dbf")
        self.assertEqual([record.tipo for record in records], ["dbf", "dbf_excluido", "dbf", "controle"])
        self.assertEqual(records[0].dados, {"CODE": "000012", "VALUE": {"$decimal": "123456789.123456"}})
        self.assertEqual(records[0].dados, records[1].dados)
        resumed = self.records(path, "dbf", checkpoint=records[1].checkpoint)
        self.assertEqual(resumed, records[2:])
        self.assertTrue(records[-1].checkpoint["done"])
        self.assertEqual(path.read_bytes(), original)

    def test_dbf_duplicate_column_names_are_preserved_positionally(self):
        record = self.records(self.dbf(duplicate=True), "dbf")[0]
        self.assertEqual(record.dados["$colunas"], ["CODE", "CODE"])
        self.assertEqual(record.dados["$valores"][0], "000012")

    def test_dbf_encoding_from_header_and_date_values_are_preserved(self):
        path = self.root / "dated.dbf"
        path.write_bytes(dbf_bytes([("LABEL", "C", 10, 0), ("DAY", "D", 8, 0)],
                                  [(False, ["Caf\u00e9", "20260101"])]))
        record = self.records(path, "dbf")[0]
        self.assertEqual(record.dados, {"LABEL": "Caf\u00e9", "DAY": {"$date": "2026-01-01"}})

    def test_dbf_numeric_asterisk_markers_are_preserved_instead_of_becoming_null(self):
        path = self.root / "markers.dbf"
        path.write_bytes(dbf_bytes([("VALUE", "N", 8, 0)],
                                  [(False, ["********"]), (False, ["**12****"]), (False, [" "])]))
        rows = self.records(path, "dbf")
        self.assertEqual(rows[0].dados["VALUE"], {"$dbf_numeric_raw_base64": base64.b64encode(b"********").decode()})
        self.assertEqual(rows[1].dados["VALUE"], {"$dbf_numeric_raw_base64": base64.b64encode(b"**12****").decode()})
        self.assertIsNone(rows[2].dados["VALUE"])

    def test_dbf_missing_memo_and_truncation_do_not_complete(self):
        memo = self.root / "memo.dbf"
        memo.write_bytes(dbf_bytes([("MEMO", "M", 10, 0)], [(False, ["1"])], version=0x83))
        with self.assertRaisesRegex(AcervoReadError, "MissingMemoFile"):
            self.records(memo, "dbf")
        path = self.dbf()
        path.write_bytes(path.read_bytes()[:-10])
        with self.assertRaises(AcervoReadError):
            self.records(path, "dbf")

    def test_dbf_stale_count_extra_records_and_bad_checkpoint_are_refused(self):
        path = self.dbf()
        with self.assertRaises(AcervoReadError):
            self.records(path, "dbf", checkpoint={"kind": "dbf", "row": 4})
        raw = bytearray(path.read_bytes())
        struct.pack_into("<I", raw, 4, 1)
        path.write_bytes(raw)
        with self.assertRaisesRegex(AcervoReadError, "alem da contagem"):
            self.records(path, "dbf")

    def test_xls_real_workbook_preserves_text_dates_duplicates_blank_rows_and_resume(self):
        path = self.root / "fictional.xls"
        path.write_bytes(zlib.decompress(base64.b64decode(_XLS)))
        original = path.read_bytes()
        records = self.records(path, "xls")
        self.assertEqual(len(records), 5)
        first = records[0].dados
        self.assertEqual(first["code"], "00012")
        self.assertEqual(first["when"], {"$excel_serial": 45292.0, "$datetime": "2024-01-01T00:00:00"})
        self.assertIs(first["flag"], True)
        self.assertTrue(all(value is None for value in records[1].dados.values()))
        self.assertEqual(records[3].dados, {"$colunas": ["same", "same"], "$valores": ["A", "B"]})
        self.assertEqual(self.records(path, "xls", checkpoint=records[0].checkpoint), records[1:])
        self.assertEqual(path.read_bytes(), original)

    def test_mdb_csv_distinguishes_empty_null_literal_sentinel_and_multiline_text(self):
        text = 'a\x1fb\x1fc\x1fd\r\n""\x1f' + legacy.MDB_NULL + '\x1f"' + legacy.MDB_NULL + '"\x1f"A\r\nB"\r\n'
        rows = list(legacy._mdb_csv(io.StringIO(text)))
        self.assertEqual(rows[1], [("", True), (legacy.MDB_NULL, False), (legacy.MDB_NULL, True), ("A\r\nB", True)])
        with self.assertRaises(AcervoReadError):
            list(legacy._mdb_csv(io.StringIO('"unterminated')))

    def mdb_run(self, output, *, checkpoint=None, code=0, diagnostics=b""):
        path = self.root / "fictional.mdb"
        path.write_bytes(b"fictional mocked access source")
        calls = []
        def popen(command, **options):
            calls.append((command, options))
            return FakeProcess(output, code=code, diagnostics=diagnostics, **options)
        with patch.object(legacy.shutil, "which", side_effect=lambda name: name), patch.object(
                legacy, "_mdb_tables", return_value=["Table with spaces"]), patch.object(
                legacy, "_mdb_count", return_value=2 if output.count(b'"0001"') == 2 else 1), patch.object(
                legacy.subprocess, "Popen", side_effect=popen):
            records = self.records(path, "mdb", checkpoint=checkpoint)
        return records, calls

    def test_mdb_streams_readonly_argv_preserves_ambiguous_values_raw_bytes_and_resume(self):
        output = ("code\x1fnote\n\"0001\"\x1f\"\"\n\"0001\"\x1f" + legacy.MDB_NULL + "\n").encode()
        records, calls = self.mdb_run(output)
        self.assertEqual([record.dados for record in records if record.tipo == "mdb"],
                         [{"code": "0001", "note": ""}, {"code": "0001", "note": {"$mdb_null_or_empty": True}}])
        raw = b"".join(record.conteudo for record in records if record.tipo == "mdb_arquivo_bloco")
        self.assertEqual(raw, b"fictional mocked access source")
        resumed, _ = self.mdb_run(output, checkpoint=records[0].checkpoint)
        self.assertEqual(resumed, records[1:])
        command, options = calls[0]
        self.assertEqual(command[:2], ["mdb-export", "-d"])
        self.assertEqual(command[-3], "--")
        self.assertEqual(command[-1], "Table with spaces")
        self.assertNotIn("shell", options)
        self.assertNotIn("-I", command)
        self.assertEqual(options["env"]["LC_ALL"], "C.UTF-8")

    def test_mdb_raw_checkpoint_seeks_without_reexport_or_native_dependencies(self):
        path = self.root / "raw.mdb"
        path.write_bytes(bytes(range(256)) * 20)
        checkpoint = {"kind": "mdb", "phase": "raw", "raw_offset": 1024,
                      "table": 1, "row": 0, "tables": ["fictional"]}
        with patch.object(legacy, "MDB_RAW_CHUNK", 1000), patch.object(
                legacy, "check_support", side_effect=AssertionError("No dependency needed for byte copy")), patch.object(
                legacy.subprocess, "run", side_effect=AssertionError("No native rescan")), patch.object(
                legacy.subprocess, "Popen", side_effect=AssertionError("No native export")):
            records = self.records(path, "mdb", checkpoint=checkpoint)
        self.assertEqual(b"".join(record.conteudo for record in records[:-1]), path.read_bytes()[1024:])
        self.assertEqual(records[0].dados["offset"], 1024)
        self.assertTrue(records[-1].checkpoint["done"])

    def test_mdb_nonzero_exit_warnings_and_possible_truncation_prevent_completion(self):
        for code, diagnostics in ((1, b""), (0, b"Warning: fictional native truncation\n")):
            with self.subTest(code=code, diagnostics=diagnostics), self.assertRaises(AcervoReadError):
                self.mdb_run(b'code\n"0001"\n', code=code, diagnostics=diagnostics)
        with patch.object(legacy, "MDB_BOUND_LIMIT", 4), self.assertRaisesRegex(AcervoReadError, "truncado"):
            self.mdb_run(b'code\n"LONG"\n')

    def test_mdb_table_catalog_is_delimited_not_whitespace_split_and_bounded(self):
        path = self.root / "fictional.mdb"
        def run(command, **options):
            self.assertEqual(command[1:3], ["-d", legacy.MDB_DELIMITER])
            options["stdout"].write(b"Table one\x1fTable two\x1f\n")
            return SimpleNamespace(returncode=0)
        with patch.object(legacy.shutil, "which", return_value="mdb-tables"), patch.object(legacy.subprocess, "run", side_effect=run):
            self.assertEqual(legacy._mdb_tables(path, {}), ["Table one", "Table two"])

    def test_mdb_declared_row_count_is_checked_without_scanning_the_source(self):
        path = self.root / "fictional.mdb"
        def run(command, **options):
            self.assertEqual(command, ["mdb-count", "--", str(path), "fictional"])
            options["stdout"].write(b"12345\n")
            return SimpleNamespace(returncode=0)
        with patch.object(legacy.shutil, "which", return_value="mdb-count"), patch.object(legacy.subprocess, "run", side_effect=run):
            self.assertEqual(legacy._mdb_count(path, "fictional", {}), 12345)

    def test_mdb_zero_exit_with_fewer_rows_than_declared_is_not_complete(self):
        output = b'code\n"0001"\n'
        def popen(command, **options):
            return FakeProcess(output, **options)
        with patch.object(legacy.shutil, "which", side_effect=lambda name: name), patch.object(
                legacy, "_mdb_tables", return_value=["T"]), patch.object(
                legacy, "_mdb_count", return_value=2), patch.object(
                legacy.subprocess, "Popen", side_effect=popen), self.assertRaisesRegex(AcervoReadError, "contagem declarada"):
            self.records(self.root / "fictional.mdb", "mdb")

    def test_bad_checkpoints_and_missing_dependencies_preserve_sources(self):
        path = self.dbf()
        for checkpoint in ({"kind": "xls"}, {"row": -1}, {"row": True}, {"done": "yes"}):
            with self.subTest(checkpoint=checkpoint), self.assertRaises(AcervoReadError):
                self.records(path, "dbf", checkpoint=checkpoint)
        with patch.object(legacy.shutil, "which", return_value=None), self.assertRaisesRegex(AcervoReadError, "mdbtools"):
            self.records(path, "mdb")
        self.assertTrue(path.is_file())


if __name__ == "__main__":
    unittest.main()
