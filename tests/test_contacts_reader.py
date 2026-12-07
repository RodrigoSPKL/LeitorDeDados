import codecs
import csv
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from leitor_dados import contacts_reader as reader_module
from leitor_dados.contacts_reader import ContactReadError, ContactReader


class ContactReaderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.path = self.root / "contatos.csv"
        self.columns = ("documento", "telefone", "observacao")

    def write(self, rows, *, encoding="utf-8", header=None):
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer, delimiter="|", lineterminator="\r\n")
        writer.writerow(self.columns if header is None else header)
        writer.writerows(rows)
        self.path.write_bytes(buffer.getvalue().encode(encoding))

    def test_preserves_text_empty_values_and_multiline_quoted_fields(self):
        rows = [["00000000000", "000000000", ""],
                ["00000000001", "000000001", 'texto|com "aspas"\r\ne outra linha ç']]
        self.write(rows)
        with ContactReader(self.path, self.columns) as reader:
            actual = list(reader)
            self.assertEqual(tuple(reader.header), self.columns)
            self.assertEqual([values for values, _ in actual], rows)
            self.assertTrue(all(isinstance(cookie, str) for _, cookie in actual))
            self.assertEqual(reader.cookie, actual[-1][1])
            reader.assert_unchanged()

    def test_seek_cookie_resumes_after_logical_record(self):
        rows = [["00000000000", "01", "ação\nlinha seguinte"],
                ["00000000001", "02", "texto|citado"],
                ["00000000002", "03", "última"]]
        self.write(rows)
        with ContactReader(self.path, self.columns) as reader:
            first_values, cookie = next(iter(reader))
            encoding = reader.encoding
            self.assertEqual(first_values, rows[0])
        with ContactReader(self.path, self.columns, encoding=encoding, resume_cookie=cookie) as reader:
            self.assertEqual([values for values, _ in reader], rows[1:])

    def test_utf16_cookie_preserves_decoder_state(self):
        rows = [["00000000000", "01", "ação"], ["00000000001", "02", "linha\nseguinte"]]
        self.write(rows, encoding="utf-16")
        with ContactReader(self.path, self.columns) as reader:
            _, cookie = next(iter(reader))
            encoding = reader.encoding
        with ContactReader(self.path, self.columns, encoding=encoding, resume_cookie=cookie) as reader:
            self.assertEqual([values for values, _ in reader], rows[1:])

    def test_auto_handles_utf8_bom_and_cp1252_without_replacement(self):
        for encoding in ("utf-8-sig", "cp1252"):
            with self.subTest(encoding=encoding):
                rows = [["00000000000", "000000000", "São João – ação"]]
                self.write(rows, encoding=encoding)
                with ContactReader(self.path, self.columns) as reader:
                    self.assertEqual([values for values, _ in reader], rows)

    def test_field_count_error_does_not_reveal_record_contents(self):
        self.write([["PRIVATE_RECORD_VALUE", "001", "texto", "extra"]])
        with self.assertRaises(ContactReadError) as caught:
            with ContactReader(self.path, self.columns) as reader:
                list(reader)
        self.assertNotIn("PRIVATE_RECORD_VALUE", str(caught.exception))

    def test_wrong_header_and_unterminated_quote_are_refused(self):
        self.write([], header=("telefone", "documento", "observacao"))
        with self.assertRaises(ContactReadError):
            with ContactReader(self.path, self.columns) as reader:
                list(reader)
        self.path.write_text('documento|telefone|observacao\n00000000000|01|"nao terminou\n', encoding="utf-8")
        with self.assertRaises(ContactReadError):
            with ContactReader(self.path, self.columns) as reader:
                list(reader)

    def test_changed_source_is_detected(self):
        self.write([["00000000000", "001", "texto"]])
        with ContactReader(self.path, self.columns) as reader:
            self.path.write_bytes(self.path.read_bytes() + b"\n")
            with self.assertRaises(ContactReadError):
                reader.assert_unchanged()

    def test_explicit_wrong_encoding_is_not_silently_repaired(self):
        self.write([["00000000000", "001", "ação"]], encoding="cp1252")
        with self.assertRaises(ContactReadError):
            with ContactReader(self.path, self.columns, encoding="utf-8") as reader:
                list(reader)

    def test_autodetection_keeps_nul_diagnostic_without_exposing_source_text(self):
        self.path.write_bytes(b"documento|telefone|observacao\nPRIVATE_ROW_VALUE|01|\x00\n")
        before = self.path.read_bytes()
        with self.assertRaises(ContactReadError) as caught:
            with ContactReader(self.path, self.columns) as reader:
                list(reader)
        self.assertIn("NUL", str(caught.exception))
        self.assertNotIn("PRIVATE_ROW_VALUE", str(caught.exception))
        self.assertEqual(self.path.read_bytes(), before)

    def test_autodetection_reports_rejected_codecs_and_byte_offset_safely(self):
        private = b"PRIVATE_ROW_VALUE"
        position = 1024 * 1024 + 7
        self.path.write_bytes(private + b"a" * (position - len(private)) + b"\x81")
        with self.assertRaises(ContactReadError) as caught:
            with ContactReader(self.path, self.columns) as reader:
                list(reader)
        message = str(caught.exception)
        self.assertIn("cp1252", message.lower())
        self.assertIn("utf-8", message.lower())
        self.assertIn(str(position), message)
        self.assertNotIn(private.decode(), message)

    def test_source_mutation_during_detection_keeps_cause(self):
        self.write([["00000000000", "01", "texto"]])

        def changed(path):
            path.write_bytes(path.read_bytes() + b"\n")
            raise reader_module.ConsolidationError("A fonte mudou durante a conferência de codificação.")

        with patch.object(reader_module, "detect", side_effect=changed):
            with self.assertRaises(ContactReadError) as caught:
                with ContactReader(self.path, self.columns) as reader:
                    list(reader)
        self.assertIn("mudou", str(caught.exception))

    def test_explicit_decode_error_reports_codec_and_byte_without_payload(self):
        self.path.write_bytes(b"documento|telefone|observacao\nPRIVATE_ROW_VALUE|01|\x81\n")
        with self.assertRaises(ContactReadError) as caught:
            with ContactReader(self.path, self.columns, encoding="utf-8") as reader:
                list(reader)
        message = str(caught.exception)
        self.assertIn("utf-8", message.lower())
        self.assertIn("byte", message.lower())
        self.assertNotIn("PRIVATE_ROW_VALUE", message)

    def test_open_oserror_reports_errno_without_untrusted_message_or_filename(self):
        self.write([["00000000000", "01", "texto"]])
        failure = OSError(5, "PRIVATE_ERROR_MESSAGE", "PRIVATE_ERROR_FILENAME")
        with patch.object(Path, "open", side_effect=failure):
            with self.assertRaises(ContactReadError) as caught:
                with ContactReader(self.path, self.columns, encoding="utf-8") as reader:
                    list(reader)
        message = str(caught.exception)
        self.assertIn("5", message)
        self.assertNotIn("PRIVATE_ERROR_MESSAGE", message)
        self.assertNotIn("PRIVATE_ERROR_FILENAME", message)

    def test_mixed_codec_preserves_valid_utf8_and_encodes_as_utf8(self):
        value = "Á São João – ação € 😀\ufeff"
        payload = value.encode("utf-8")
        self.assertEqual(codecs.lookup("utf_8_cp1252").name, "utf-8-cp1252")
        self.assertEqual(payload.decode("utf-8-cp1252"), value)
        self.assertEqual(value.encode("utf-8-cp1252"), payload)

    def test_mixed_codec_recovers_only_invalid_utf8_as_cp1252(self):
        payload = b"legado=\xc3OZI; caf\xe9; " + "UTF8=Á; preço=€".encode("utf-8")
        self.assertEqual(payload.decode("utf-8-cp1252"), "legado=ÃOZI; café; UTF8=Á; preço=€")
        self.assertEqual(b"\x93texto\x94 \x80".decode("utf-8-cp1252"), "“texto” €")
        self.assertEqual(b"fim\xc3".decode("utf-8-cp1252"), "fimÃ")

    def test_mixed_incremental_decoder_is_independent_of_chunk_boundaries(self):
        payload = "Á😀".encode("utf-8") + b"\xc3OZI caf\xe9 final\xe2\x82"
        expected = "Á😀ÃOZI café finalâ‚"
        for size in (1, 2, 3, 7, len(payload)):
            with self.subTest(chunk_size=size):
                decoder = codecs.getincrementaldecoder("utf-8-cp1252")()
                pieces = [decoder.decode(payload[start:start + size], final=False)
                          for start in range(0, len(payload), size)]
                pieces.append(decoder.decode(b"", final=True))
                self.assertEqual("".join(pieces), expected)

    def test_mixed_decoder_state_can_be_restored_and_reset(self):
        decoder = codecs.getincrementaldecoder("utf-8-cp1252")()
        self.assertEqual(decoder.decode(b"a\xc3", final=False), "a")
        state = decoder.getstate()
        restored = codecs.getincrementaldecoder("utf-8-cp1252")()
        restored.setstate(state)
        self.assertEqual(restored.decode(b"\x81\xc3O", final=True), "ÁÃO")
        restored.reset()
        self.assertEqual(restored.decode(b"\xc3", final=True), "Ã")

    def test_mixed_codec_refuses_undefined_cp1252_bytes_and_lossy_error_policies(self):
        for byte in (0x81, 0x8D, 0x8F, 0x90, 0x9D):
            with self.subTest(undefined_byte=byte):
                with self.assertRaises(UnicodeDecodeError):
                    bytes([byte]).decode("utf-8-cp1252")
        for errors in ("ignore", "replace", "surrogateescape", "backslashreplace"):
            with self.subTest(errors=errors):
                with self.assertRaises(ValueError):
                    b"\x81".decode("utf-8-cp1252", errors=errors)
                with self.assertRaises(ValueError):
                    codecs.getincrementaldecoder("utf-8-cp1252")(errors=errors)
                with self.assertRaises(ValueError):
                    "texto".encode("utf-8-cp1252", errors=errors)
        decoder = codecs.getincrementaldecoder("utf-8-cp1252")()
        decoder.errors = "ignore"
        with self.assertRaises(ValueError):
            decoder.decode(b"\x81", final=True)

    def test_mixed_reader_multiline_and_cookie_resume_preserve_text_and_source(self):
        self.path.write_bytes(
            b'documento|telefone|observacao\r\n'
            b'00000000000|01|"legado \xc3OZI|caf\xe9\r\nsegunda linha"\r\n'
            b'00000000001|02|' + "UTF8 Á ação".encode("utf-8") + b'\r\n'
            b'00000000002|03|fim\xe9'
        )
        before = self.path.read_bytes()
        with ContactReader(self.path, self.columns, encoding="utf-8-cp1252") as reader:
            first, cookie = next(reader)
            encoding = reader.encoding
            self.assertEqual(first, ["00000000000", "01", "legado ÃOZI|café\r\nsegunda linha"])
            expected_rest = [["00000000001", "02", "UTF8 Á ação"], ["00000000002", "03", "fimé"]]
            self.assertEqual([values for values, _ in reader], expected_rest)
        with ContactReader(self.path, self.columns, encoding=encoding, resume_cookie=cookie) as reader:
            self.assertEqual([values for values, _ in reader], expected_rest)
            reader.assert_unchanged()
        self.assertEqual(self.path.read_bytes(), before)

    def test_mixed_reader_preserves_utf8_across_textio_buffer_boundary(self):
        header = b"documento|telefone|observacao\n"
        prefix = b"00000000000|01|"
        padding = b"a" * (8191 - len(header) - len(prefix))
        self.path.write_bytes(header + prefix + padding + b"\xc3\x81\xc3O\n00000000001|02|caf\xe9\n")
        with ContactReader(self.path, self.columns, encoding="utf-8-cp1252") as reader:
            values, cookie = next(reader)
            self.assertEqual(values[2], padding.decode("ascii") + "ÁÃO")
        with ContactReader(self.path, self.columns, encoding="utf-8-cp1252", resume_cookie=cookie) as reader:
            self.assertEqual([values for values, _ in reader], [["00000000001", "02", "café"]])

    def test_mixed_reader_is_opt_in_and_still_refuses_undefined_bytes_safely(self):
        self.path.write_bytes(b"documento|telefone|observacao\n00000000000|01|\xc3O \xc3\x81\n")
        with self.assertRaises(ContactReadError):
            with ContactReader(self.path, self.columns) as reader:
                list(reader)
        self.path.write_bytes(b"documento|telefone|observacao\nPRIVATE_ROW_VALUE|01|\x81\n")
        before = self.path.read_bytes()
        with self.assertRaises(ContactReadError) as caught:
            with ContactReader(self.path, self.columns, encoding="utf-8-cp1252") as reader:
                list(reader)
        self.assertNotIn("PRIVATE_ROW_VALUE", str(caught.exception))
        self.assertIn("utf-8-cp1252", str(caught.exception))
        self.assertEqual(self.path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
