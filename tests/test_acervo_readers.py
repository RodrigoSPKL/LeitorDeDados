"""Fictitious sources exercise restart boundaries and loss-aware record values."""
from contextlib import closing, contextmanager
import csv
import hashlib
import io
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from leitor_dados import acervo_readers as readers
from leitor_dados.acervo_types import AcervoReadError


class AcervoReadersTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def path(self, name, content=b""):
        path = self.root / name
        path.write_bytes(content)
        return path

    def read(self, path, kind, **kwargs):
        with closing(readers.read_source(path, kind=kind, **kwargs)) as source:
            records = list(source)
        self.assertEqual(records[-1].tipo, "controle")
        self.assertTrue(records[-1].checkpoint["done"])
        return records[:-1], records[-1].checkpoint

    def csv_file(self, rows, *, header=("code", "name", "note"), encoding="utf-8"):
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer, delimiter="|", lineterminator="\r\n")
        writer.writerow(header)
        writer.writerows(rows)
        return self.path("source.csv", buffer.getvalue().encode(encoding))

    def test_csv_multiline_utf8_checkpoint_seeks_after_the_logical_record(self):
        rows = [["0001", "Ação", 'one|two\r\nwith "quotes"'],
                ["0002", "Outra", ""], ["0002", "Outra", ""]]
        path = self.csv_file(rows)
        with closing(readers.read_source(path, kind="csv")) as source:
            first = next(source)
        self.assertEqual(first.dados, dict(zip(("code", "name", "note"), rows[0])))
        with patch.object(readers, "_encoding", side_effect=AssertionError("Resume must use saved decoder")):
            remaining, done = self.read(path, "csv", checkpoint=first.checkpoint)
        self.assertEqual([item.dados["code"] for item in remaining], ["0002", "0002"])
        self.assertEqual(done["ordinal"], 3)
        self.assertIsInstance(first.checkpoint["cookie"], str)

    def test_csv_utf16_bom_and_cp1252_strict_auto_keep_accents_and_zeros(self):
        rows = [["0001", "São João – exemplo", "data\nnext line"], ["0002", "Café", ""]]
        for encoding in ("utf-8-sig", "utf-16", "utf-32", "cp1252"):
            with self.subTest(encoding=encoding):
                path = self.csv_file(rows, encoding=encoding)
                with closing(readers.read_source(path, kind="csv")) as source:
                    first = next(source)
                tail, _ = self.read(path, "csv", checkpoint=first.checkpoint)
                self.assertEqual(first.dados["name"], rows[0][1])
                self.assertEqual(tail[0].dados, dict(zip(("code", "name", "note"), rows[1])))

    def test_duplicate_blank_headers_ragged_rows_and_blank_rows_keep_every_value(self):
        path = self.path("irregular.csv", b"code|code|\n0001|0002|tail\n0003|extra|tail|more\n\n")
        records, done = self.read(path, "csv")
        self.assertEqual(len(records), 3)
        self.assertEqual(records[0].dados, {"$colunas": ["code", "code", ""], "$valores": ["0001", "0002", "tail"]})
        self.assertEqual(records[1].dados["$valores"], ["0003", "extra", "tail", "more"])
        self.assertEqual(records[2].dados["$valores"], [])
        self.assertTrue(all(item.tipo == "csv_irregular" for item in records))
        self.assertEqual(done["ordinal"], 3)

    def test_empty_and_header_only_csv_have_a_completed_checkpoint(self):
        for content in (b"", b"code|name\r\n"):
            with self.subTest(content=content):
                records, done = self.read(self.path("empty.csv", content), "csv")
                self.assertEqual(records, [])
                self.assertEqual(done["ordinal"], 0)

    def test_unclosed_csv_quote_fails_without_exposing_or_discarding_the_record(self):
        content = b'code|name\n0001|"PRIVATE_FIXTURE_PAYLOAD\n'
        path = self.path("bad.csv", content)
        with self.assertRaises(AcervoReadError) as caught:
            self.read(path, "csv")
        self.assertEqual(caught.exception.details["exception"], "Error")
        self.assertNotIn("PRIVATE_FIXTURE_PAYLOAD", str(caught.exception))
        self.assertEqual(path.read_bytes(), content)

    def test_text_keeps_blank_lines_spaces_first_line_and_resume(self):
        path = self.path("text.txt", " first \r\n\r\núltima".encode("utf-8"))
        with closing(readers.read_source(path, kind="text")) as source:
            first = next(source)
        tail, done = self.read(path, "text", checkpoint=first.checkpoint)
        self.assertEqual(first.dados, {"texto": " first "})
        self.assertEqual([item.dados for item in tail], [{"texto": ""}, {"texto": "última"}])
        self.assertEqual(done["ordinal"], 3)

    def test_large_text_line_fragments_are_bounded_restartable_and_do_not_split_crlf(self):
        original = "abcdefghijklmnop\r\nnext\r\n"
        path = self.path("large.sql", original.encode())
        with patch.object(readers, "TEXT_FRAGMENT", 8):
            with closing(readers.read_source(path, kind="text")) as source:
                first = next(source)
            tail, _ = self.read(path, "text", checkpoint=first.checkpoint)
        records = [first, *tail]
        self.assertEqual("".join(item.dados["texto"] for item in records), "abcdefghijklmnopnext")
        self.assertEqual(records[0].tipo, "texto_fragmento")
        self.assertTrue(records[1].dados["continuacao"])
        self.assertEqual(records[-1].dados, {"texto": "next"})
        self.assertEqual(path.read_bytes(), original.encode())

    def test_sql_text_is_never_sent_to_a_database(self):
        content = b"DROP TABLE important;\nATTACH '/fictional' AS other;\n"
        path = self.path("input.sql", content)
        with patch.object(readers.sqlite3, "connect", side_effect=AssertionError("SQL must remain text")):
            records, _ = self.read(path, "text")
        self.assertEqual(records[0].dados["texto"], "DROP TABLE important;")

    def test_auto_sampling_does_not_scan_file_and_later_invalid_bytes_fail_strictly(self):
        content = b"ASCII line\n" * 8 + b"PRIVATE_FIXTURE_\xff\n"
        path = self.path("later.txt", content)
        with patch.object(readers, "SAMPLE_BYTES", 16), self.assertRaises(AcervoReadError) as caught:
            self.read(path, "text")
        self.assertEqual(caught.exception.details["exception"], "UnicodeDecodeError")
        self.assertNotIn("PRIVATE_FIXTURE", str(caught.exception))
        self.assertEqual(path.read_bytes(), content)

    def test_utf8_character_at_sample_boundary_is_not_misclassified(self):
        path = self.path("boundary.txt", "aaaé\n".encode())
        with patch.object(readers, "SAMPLE_BYTES", 4):
            records, done = self.read(path, "text")
        self.assertEqual(records[0].dados["texto"], "aaaé")
        self.assertEqual(done["encoding"], "utf-8-sig")

    def test_explicit_mixed_codec_preserves_valid_utf8_and_recovers_cp1252_with_seek(self):
        path = self.path("mixed.txt", b"first\r\nlegacy \xc3X\r\nvalid \xc3\x81\r\n")
        with closing(readers.read_source(path, kind="text", encoding="utf-8-cp1252")) as source:
            first = next(source)
        tail, done = self.read(path, "text", encoding="utf-8-cp1252", checkpoint=first.checkpoint)
        self.assertEqual([item.dados["texto"] for item in tail], ["legacy ÃX", "valid Á"])
        self.assertEqual(done["encoding"], "utf-8-cp1252")
        invalid = self.path("undefined.txt", b"undefined \x81\n")
        with self.assertRaises(AcervoReadError):
            self.read(invalid, "text", encoding="utf-8-cp1252")

    def test_binary_attachments_are_exact_bounded_and_resume_without_repeating_chunks(self):
        content = bytes(range(256)) * 20
        path = self.path("payload.exe", content)
        with patch.object(readers, "BINARY_CHUNK", 997):
            with closing(readers.read_source(path, kind="binary")) as source:
                first = next(source)
            tail, done = self.read(path, "binary", checkpoint=first.checkpoint)
        actual = b"".join(item.conteudo for item in [first, *tail])
        self.assertEqual(actual, content)
        self.assertTrue(all(len(item.conteudo) <= 997 for item in [first, *tail]))
        self.assertEqual(done["offset"], len(content))
        self.assertEqual([item.dados["bloco"] for item in [first, *tail]], list(range(1, done["ordinal"] + 1)))

    def test_empty_binary_is_preserved_as_one_empty_chunk(self):
        path = self.path("empty.bin")
        records, done = self.read(path, "binary")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].conteudo, b"")
        tail, _ = self.read(path, "binary", checkpoint=records[0].checkpoint)
        self.assertEqual(tail, [])
        self.assertEqual(done["ordinal"], 1)

    def database(self, name="source.db", *, without_rowid=False):
        path = self.root / name
        with closing(sqlite3.connect(path)) as source, source:
            source.execute("CREATE TABLE example(code TEXT PRIMARY KEY, note BLOB)" + (" WITHOUT ROWID" if without_rowid else ""))
            source.executemany("INSERT INTO example VALUES(?,?)", [("0001", b"\x00\xff"), ("0002", None), ("0003", b"same")])
            source.execute('CREATE TABLE "second table"(value TEXT)')
            source.executemany('INSERT INTO "second table" VALUES(?)', [("repeat",), ("repeat",)])
        return path

    def test_sqlite_rowid_and_without_rowid_resume_preserve_blobs_duplicates_and_source_bytes(self):
        for without in (False, True):
            with self.subTest(without_rowid=without):
                path = self.database(f"source-{without}.db", without_rowid=without)
                digest = hashlib.sha256(path.read_bytes()).digest()
                with closing(readers.read_source(path, kind="sqlite")) as source:
                    first = next(source)
                tail, done = self.read(path, "sqlite", checkpoint=first.checkpoint)
                self.assertEqual(first.dados, {"code": "0001", "note": {"$bytes_base64": "AP8="}})
                self.assertEqual(len(tail), 4)
                self.assertEqual([item.dados for item in tail[-2:]], [{"value": "repeat"}, {"value": "repeat"}])
                self.assertEqual(done["ordinal"], 5)
                self.assertEqual(hashlib.sha256(path.read_bytes()).digest(), digest)

    def test_sqlite_hot_sidecar_or_view_is_refused_before_reading_records(self):
        path = self.database()
        sidecar = self.path("source.db-wal", b"pending")
        with self.assertRaises(AcervoReadError):
            self.read(path, "sqlite")
        sidecar.unlink()
        with closing(sqlite3.connect(path)) as source, source:
            source.execute("CREATE VIEW sample_view AS SELECT * FROM example")
        with self.assertRaises(AcervoReadError):
            self.read(path, "sqlite")

    def test_sqlite_shadowed_rowid_aliases_use_a_safe_fallback(self):
        path = self.root / "shadow.db"
        with closing(sqlite3.connect(path)) as source, source:
            source.execute("CREATE TABLE data(rowid TEXT, _rowid_ TEXT, oid TEXT)")
            source.executemany("INSERT INTO data VALUES(?,?,?)", [("A", "B", "C"), ("A", "B", "C")])
        with closing(readers.read_source(path, kind="sqlite")) as source:
            first = next(source)
        tail, _ = self.read(path, "sqlite", checkpoint=first.checkpoint)
        self.assertEqual([first.dados, tail[0].dados], [{"rowid": "A", "_rowid_": "B", "oid": "C"}] * 2)

    def test_xlsx_uses_safe_existing_reader_and_restart_ordinal(self):
        from openpyxl import Workbook
        path = self.root / "source.xlsx"
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "fictitious"
        sheet.append(["code", "amount"])
        sheet.append(["0001", 1])
        sheet.append(["0001", "=1+2"])
        workbook.save(path)
        workbook.close()
        with closing(readers.read_source(path, kind="xlsx")) as source:
            first = next(source)
        tail, done = self.read(path, "xlsx", checkpoint=first.checkpoint)
        self.assertEqual(first.dados, {"code": "0001", "amount": 1})
        self.assertEqual(tail[0].dados["amount"], {"$excel_formula": "=1+2", "cached": None})
        self.assertEqual(done["ordinal"], 2)

    def test_modified_source_is_detected_at_eof(self):
        path = self.path("changed.txt", b"first\nsecond\n")
        with closing(readers.read_source(path, kind="text")) as source:
            next(source)
            path.write_bytes(b"different source contents\n")
            with self.assertRaises(AcervoReadError):
                list(source)

    def test_invalid_checkpoint_or_decoder_change_is_refused(self):
        path = self.path("source.txt", b"line\n")
        for checkpoint in ({"kind": "csv"}, {"kind": "text", "cookie": "-1"},
                           {"kind": "text", "cookie": "99999999"},
                           {"kind": "text", "ordinal": True}):
            with self.subTest(checkpoint=checkpoint), self.assertRaises(AcervoReadError):
                self.read(path, "text", checkpoint=checkpoint)
        with self.assertRaises(AcervoReadError):
            self.read(path, "text", encoding="cp1252", checkpoint={"kind": "text", "encoding": "utf-8-sig", "cookie": "0"})

    def test_deferred_csv_cookie_is_emitted_at_request_and_resumes_utf16_multiline(self):
        rows = [["0001", "Ação", "one\r\ntwo"], ["0002", "Café", "next"], ["0003", "Á", ""]]
        path = self.csv_file(rows, encoding="utf-16")
        requested = [False]
        with closing(readers.read_source(path, kind="csv", checkpoint_requested=lambda: requested[0])) as source:
            first = next(source)
            self.assertNotIn("cookie", first.checkpoint)
            requested[0] = True
            marker = next(source)
            self.assertEqual(marker.tipo, "checkpoint")
            self.assertEqual(marker.checkpoint["ordinal"], 1)
            self.assertIn("cookie", marker.checkpoint)
        tail, done = self.read(path, "csv", checkpoint=marker.checkpoint)
        self.assertEqual([item.dados["code"] for item in tail], ["0002", "0003"])
        self.assertEqual(tail[0].dados["name"], "Café")
        self.assertEqual(done["ordinal"], 3)

    def test_deferred_text_cookie_does_not_depend_on_a_closed_stream(self):
        for encoding in ("utf-8", "utf-16", "cp1252"):
            with self.subTest(encoding=encoding):
                path = self.path("deferred.txt", "ação\r\n\r\núltima".encode(encoding))
                requested = [False]
                with closing(readers.read_source(path, kind="text", checkpoint_requested=lambda: requested[0])) as source:
                    first = next(source)
                    self.assertEqual(first.dados["texto"], "ação")
                    self.assertNotIn("cookie", first.checkpoint)
                    requested[0] = True
                    marker = next(source)
                tail, _ = self.read(path, "text", checkpoint=marker.checkpoint)
                self.assertEqual([item.dados["texto"] for item in tail], ["", "última"])

    def test_requested_checkpoint_precedes_a_failure_in_the_next_csv_record(self):
        path = self.path("next-fails.csv", b'code|name\n0001|good\n0002|"PRIVATE_BAD_ROW\n')
        requested = [False]
        with closing(readers.read_source(path, kind="csv", checkpoint_requested=lambda: requested[0])) as source:
            first = next(source)
            requested[0] = True
            marker = next(source)
            self.assertEqual(first.dados["code"], "0001")
            self.assertEqual(marker.tipo, "checkpoint")
            requested[0] = False
            with self.assertRaises(AcervoReadError):
                next(source)
        with closing(readers.read_source(path, kind="csv", checkpoint=marker.checkpoint)) as resumed:
            with self.assertRaises(AcervoReadError):
                next(resumed)
        self.assertEqual(marker.checkpoint["ordinal"], 1)

    def test_deferred_final_control_covers_empty_header_only_and_unrequested_tail(self):
        examples = [("csv", "empty.csv", b"", 0), ("csv", "header.csv", b"code|name\n", 0),
                    ("text", "empty.txt", b"", 0), ("text", "tail.txt", b"one\ntwo\n", 2)]
        for kind, name, payload, expected in examples:
            with self.subTest(kind=kind, name=name):
                path = self.path(name, payload)
                records = list(readers.read_source(path, kind=kind, checkpoint_requested=lambda: False))
                self.assertEqual(records[-1].tipo, "controle")
                final = records[-1].checkpoint
                self.assertIn("cookie", final)
                self.assertEqual(final["ordinal"], expected)
                self.assertTrue(final["done"])
                self.assertTrue(all("cookie" not in record.checkpoint for record in records[:-1]))

    def test_deferred_tell_calls_scale_with_batches_instead_of_rows(self):
        original_stream = readers._text_stream
        count = [0]

        class CountedStream:
            def __init__(self, wrapped):
                self.wrapped = wrapped

            def __getattr__(self, name):
                return getattr(self.wrapped, name)

            def tell(self):
                count[0] += 1
                return self.wrapped.tell()

        @contextmanager
        def counted(*args, **kwargs):
            with original_stream(*args, **kwargs) as (stream, signature):
                yield CountedStream(stream), signature

        for kind in ("csv", "text"):
            with self.subTest(kind=kind):
                total, batch_size = 513, 64
                if kind == "csv":
                    path = self.csv_file([[f"{number:04d}", "ação", "line\r\nnext"] for number in range(total)])
                else:
                    path = self.path("mac-lines.txt", ("ação\r" * total).encode())
                requested = [False]
                actual = markers = 0
                count[0] = 0
                saved = None
                with patch.object(readers, "_text_stream", counted), closing(
                        readers.read_source(path, kind=kind, checkpoint_requested=lambda: requested[0])) as source:
                    for item in source:
                        if item.tipo == "checkpoint":
                            markers += 1
                            saved = saved or item.checkpoint
                            requested[0] = False
                        elif item.tipo != "controle":
                            actual += 1
                            if actual % batch_size == 0:
                                requested[0] = True
                self.assertEqual(actual, total)
                self.assertEqual(markers, total // batch_size)
                self.assertLessEqual(count[0], markers + 3)
                remaining, _ = self.read(path, kind, checkpoint=saved)
                self.assertEqual(len(remaining), total - batch_size)


if __name__ == "__main__":
    unittest.main()
