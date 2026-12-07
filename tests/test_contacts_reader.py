import csv
import io
from pathlib import Path
import tempfile
import unittest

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


if __name__ == "__main__":
    unittest.main()
