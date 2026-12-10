"""The server hides only the same narrowly defined auxiliary text as the UI."""
import json
import shutil
import subprocess
import unittest
from unittest.mock import patch

from leitor_dados import acervo_visibility as visibility


def text(value, **extra):
    return json.dumps({"texto": value, **extra}, ensure_ascii=False)


class AcervoVisibilityTests(unittest.TestCase):
    def test_only_literal_empty_text_is_hidden(self):
        self.assertEqual(visibility.hidden_text_reason(text("")), "empty")
        for value in (" ", "\t\n\r", "\u00a0\ufeff", "FICTITIOUS TEXT", "0"):
            with self.subTest(value=value):
                self.assertIsNone(visibility.hidden_text_reason(text(value)))

    def test_exact_titles_may_be_trimmed_but_not_casefolded_or_matched_as_substrings(self):
        titles = ("Legal Entity Data - Basic", "01 - Dados de Pessoa Física - Básico")
        for title in titles:
            with self.subTest(title=title):
                self.assertEqual(visibility.hidden_text_reason(text(" \n" + title + "\t ")), "title")
                for changed in (title.lower(), title + ":", "Prefix " + title, title + " FICTITIOUS"):
                    self.assertIsNone(visibility.hidden_text_reason(text(changed)))

    def test_separator_requires_three_actual_em_dash_or_middle_dot_symbols(self):
        for value in ("———", "···", "— · —", "\n —\t·\n—\r "):
            self.assertEqual(visibility.hidden_text_reason(text(value)), "separator")
        for value in ("—", "··", " — · ", "---", "–––", "───", "—·—X", "—·—1", "—·—-"):
            with self.subTest(value=value):
                self.assertIsNone(visibility.hidden_text_reason(text(value)))

    def test_only_a_single_string_text_field_is_eligible(self):
        values = [text("", name="FICTITIOUS"), text("———", id=1), '{"other":""}',
                  '{"texto":null}', '{"texto":0}', '{"texto":false}', '{"texto":[]}',
                  '{"texto":{}}', '"texto"', '[{"texto":""}]', 'null', 'true', '1']
        for value in values:
            with self.subTest(value=value):
                self.assertIsNone(visibility.hidden_text_reason(value))

    def test_binary_truncated_and_nontext_values_bypass_json_parsing(self):
        cases = [(None, 0, False), (b'{"texto":""}', 0, False), (1, 0, False),
                 (text(""), 1, False), (text(""), 0, True)]
        with patch.object(visibility.json, "loads") as loads:
            for value, binary, truncated in cases:
                self.assertIsNone(visibility.hidden_text_reason(value, binary, text_truncated=truncated))
            loads.assert_not_called()

    def test_malformed_and_nonstandard_json_is_preserved(self):
        values = ['{"texto":""', '{"texto":"",}', '{"texto":"\\x00"}',
                  '{"texto":NaN,"texto":""}', '{"texto":Infinity,"texto":""}',
                  '\ufeff{"texto":""}', '\u0085{"texto":""}']
        for value in values:
            with self.subTest(value=value):
                self.assertIsNone(visibility.hidden_text_reason(value))

    def test_escaped_keys_titles_and_separator_characters_are_recognized(self):
        for value in ('{"\\u0074exto":""}', '{"t\\u0065xto":""}'):
            self.assertEqual(visibility.hidden_text_reason(value), "empty")
        title = json.dumps({"texto": "01 - Dados de Pessoa Física - Básico"}, ensure_ascii=True)
        self.assertEqual(visibility.hidden_text_reason(title), "title")
        self.assertEqual(visibility.hidden_text_reason('{"texto":"\\u2014\\u00b7\\u2014"}'), "separator")

    def test_full_text_can_exceed_the_preview_size(self):
        self.assertEqual(visibility.hidden_text_reason(text("—·" * 6000)), "separator")
        self.assertEqual(visibility.hidden_text_reason(text(" " * 9000 + "Legal Entity Data - Basic")), "title")
        self.assertIsNone(visibility.hidden_text_reason(text("—" * 9000 + "FICTITIOUS")))
        self.assertIsNone(visibility.hidden_text_reason(text("—" * 9000), text_truncated=True))

    def test_javascript_whitespace_is_not_pythons_broader_whitespace(self):
        for space in ("\ufeff", "\u00a0", "\u1680", "\u2007", "\u2028", "\u2029", "\u202f", "\u3000"):
            with self.subTest(space=space):
                self.assertEqual(visibility.hidden_text_reason(text(space + "Legal Entity Data - Basic" + space)), "title")
                self.assertEqual(visibility.hidden_text_reason(text("—" + space + "·" + space + "—")), "separator")
        for other in ("\u0085", "\u001c", "\u001f", "\u180e", "\u200b"):
            with self.subTest(other=other):
                self.assertIsNone(visibility.hidden_text_reason(text(other + "Legal Entity Data - Basic")))
                self.assertIsNone(visibility.hidden_text_reason(text("—" + other + "··")))

    def test_json_duplicate_keys_follow_javascript_last_value_semantics(self):
        self.assertEqual(visibility.hidden_text_reason('{"texto":"FICTITIOUS","texto":""}'), "empty")
        self.assertIsNone(visibility.hidden_text_reason('{"texto":"","texto":"FICTITIOUS"}'))

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed for the independent JS comparison")
    def test_boundary_cases_match_javascript_semantics(self):
        cases = [text(value) for value in ("", " ", "———", "—·", "— · —", "Legal Entity Data - Basic",
                                          "\ufeffLegal Entity Data - Basic\ufeff", "\u0085Legal Entity Data - Basic",
                                          "—\ufeff·—", "—\u0085·—", "01 - Dados de Pessoa Física - Básico")]
        cases.extend(['{"\\u0074exto":""}', '{"texto":NaN,"texto":""}', text("———", extra=1), text("—" * 10000)])
        script = r'''
const fs = require('node:fs');
function hidden(raw) {
  try {
    const data = JSON.parse(raw);
    if (!data || typeof data !== 'object' || Array.isArray(data) || Object.keys(data).length !== 1 ||
        !Object.prototype.hasOwnProperty.call(data, 'texto') || typeof data.texto !== 'string') return null;
    if (data.texto === '') return 'empty';
    const value = data.texto.trim();
    if (value === 'Legal Entity Data - Basic' || value === '01 - Dados de Pessoa Física - Básico') return 'title';
    return value && /^[\s\u2014\u00b7]+$/u.test(value) && value.replace(/\s/gu, '').length >= 3 ? 'separator' : null;
  } catch (_) { return null; }
}
process.stdout.write(JSON.stringify(JSON.parse(fs.readFileSync(0, 'utf8')).map(hidden)));
'''
        result = subprocess.run([shutil.which("node"), "-e", script], input=json.dumps(cases),
                                capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([visibility.hidden_text_reason(value) for value in cases], json.loads(result.stdout))


if __name__ == "__main__":
    unittest.main()
