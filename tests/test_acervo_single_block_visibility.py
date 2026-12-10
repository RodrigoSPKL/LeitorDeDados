"""Physical cleanup decisions require a confirmed sole binary block source."""
import json
import unittest
from unittest.mock import patch

from leitor_dados import acervo_visibility as visibility


def descriptor(block=1, size=3751, **extra):
    return json.dumps({"bloco": block, "bytes": size, **extra})


class AcervoSingleBlockVisibilityTests(unittest.TestCase):
    def hidden(self, raw, size=3751, **options):
        return visibility.hidden_record_reason(raw, size,
                                               source_rows=options.pop("source_rows", 1),
                                               source_format=options.pop("source_format", "binary"),
                                               ordinal=options.pop("ordinal", 1),
                                               has_binary=options.pop("has_binary", True),
                                               record_type=options.pop("record_type", "arquivo_bloco"),
                                               **options)

    def test_only_a_complete_single_source_block_is_hidden_including_empty_files(self):
        self.assertEqual(self.hidden(descriptor()), "single_binary")
        self.assertEqual(self.hidden(descriptor(size=0), size=0), "single_binary")
        self.assertTrue(visibility.single_binary_descriptor(descriptor(), 3751, record_type="arquivo_bloco"))
        self.assertIsNone(visibility.hidden_record_reason(descriptor(), 3751))

    def test_source_count_must_be_the_exact_integer_one(self):
        for count in (None, 0, 2, -1, True, False, 1.0, "1", [], {}):
            with self.subTest(count=count):
                self.assertIsNone(self.hidden(descriptor(), source_rows=count))

    def test_structured_text_and_access_original_chunks_are_preserved(self):
        for kind in (None, "", "texto", "registro", "csv_irregular", "mdb_arquivo_bloco", "ARQUIVO_BLOCO"):
            with self.subTest(kind=kind):
                self.assertIsNone(self.hidden(descriptor(), record_type=kind))

    def test_binary_source_format_first_ordinal_and_nonnull_payload_are_required(self):
        for source_format in (None, "", "text", "csv", "sqlite", "mdb", "BINARY"):
            with self.subTest(source_format=source_format):
                self.assertIsNone(self.hidden(descriptor(), source_format=source_format))
        for ordinal in (None, 0, 2, -1, True, False, 1.0, "1"):
            with self.subTest(ordinal=ordinal):
                self.assertIsNone(self.hidden(descriptor(), ordinal=ordinal))
        for has_binary in (False, None, 0, 1, "True", b"", []):
            with self.subTest(has_binary=has_binary):
                self.assertIsNone(self.hidden(descriptor(), has_binary=has_binary))
        raw = descriptor()
        contexts = ({"source_rows": 1}, {"source_rows": 1, "source_format": "binary"},
                    {"source_rows": 1, "source_format": "binary", "ordinal": 1})
        for context in contexts:
            with self.subTest(context=context):
                self.assertIsNone(visibility.hidden_record_reason(raw, 3751, record_type="arquivo_bloco", **context))

    def test_block_number_and_byte_count_must_be_exact_matching_integers(self):
        for block in (0, 2, -1, True, False, 1.0, "1", None):
            with self.subTest(block=block):
                self.assertIsNone(self.hidden(descriptor(block=block)))
        for size in (-1, True, False, 3751.0, "3751", None):
            with self.subTest(size=size):
                self.assertIsNone(self.hidden(descriptor(size=size)))
        for payload_size in (-1, True, False, 3751.0, "3751", None, 3750, 3752):
            with self.subTest(payload_size=payload_size):
                self.assertIsNone(self.hidden(descriptor(), size=payload_size))

    def test_extra_fields_other_shapes_and_malformed_json_are_never_removed(self):
        values = [descriptor(name="FICTITIOUS"), descriptor(texto="FICTITIOUS"),
                  '{"bloco":1}', '{"bytes":3751}', '[{"bloco":1,"bytes":3751}]',
                  '"bloco"', 'null', '{"bloco":1,"bytes":3751', '{"bloco":1,"bytes":3751,}',
                  '{"bloco":NaN,"bloco":1,"bytes":3751}',
                  '{"bloco":1,"bytes":Infinity}',
                  '{"bloco":2,"bloco":1,"bytes":3751}',
                  '{"bloco":1,"bytes":3,"bytes":3751}',
                  '\ufeff{"bloco":1,"bytes":3751}']
        for raw in values:
            with self.subTest(raw=raw):
                self.assertIsNone(self.hidden(raw))

    def test_valid_json_spacing_order_and_escaped_keys_are_supported(self):
        for raw in (' { "bytes": 3751, "bloco": 1 }\n',
                    '{"\\u0062loco":1,"bytes":3751}',
                    '{"bloco":1,"b\\u0079tes":3751}'):
            with self.subTest(raw=raw):
                self.assertEqual(self.hidden(raw), "single_binary")

    def test_full_descriptor_may_exceed_preview_but_a_truncated_preview_is_preserved(self):
        raw = " " * 9000 + descriptor()
        self.assertEqual(self.hidden(raw), "single_binary")
        self.assertIsNone(self.hidden(raw, text_truncated=True))

    def test_obvious_non_descriptors_and_missing_context_do_not_parse_json(self):
        with patch.object(visibility.json, "loads") as loads:
            for raw in (None, b'{"bloco":1,"bytes":3751}', 1, "FICTITIOUS RAW TEXT"):
                self.assertIsNone(self.hidden(raw))
            self.assertIsNone(self.hidden(descriptor(), source_rows=2))
            self.assertIsNone(self.hidden(descriptor(), record_type="registro"))
            self.assertIsNone(self.hidden(descriptor(), text_truncated=True))
            loads.assert_not_called()

    def test_existing_text_filters_keep_the_same_semantics_with_any_source_context(self):
        for value in ("", " ", "Legal Entity Data - Basic", " 01 - Dados de Pessoa Física - Básico ",
                      "— · —", "---", "FICTITIOUS", "—" * 10000):
            raw = json.dumps({"texto": value}, ensure_ascii=False)
            for byte_count in (0, 1):
                with self.subTest(value=value[:30], binary=byte_count):
                    expected = visibility.hidden_text_reason(raw, byte_count)
                    self.assertEqual(self.hidden(raw, size=byte_count), expected)
                    self.assertEqual(visibility.hidden_record_reason(raw, byte_count), expected)

    def test_cleanup_policy_version_is_explicit(self):
        self.assertEqual(visibility.CLEANUP_POLICY, "2")


if __name__ == "__main__":
    unittest.main()
