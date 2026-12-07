from contextlib import closing
import csv
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from leitor_dados import contacts_import as importer
from leitor_dados.contacts_import import ContactImportError, HEADERS, import_contacts


class ContactImportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.inputs = self.root / "Exportacao ficticia"
        self.inputs.mkdir()
        self.output = self.root / "consultas" / "contatos.sqlite"
        self.phone = ["F", "00000000000", "61", "000000000", "", "A", "2026-01-01", "0", "0", "0", "0"]
        self.address = ["F", "00000000000", "00000000", "DF", "CIDADE FICTICIA", "", "RUA FICTICIA", "-0.00", "0.00", "2026-01-01"]
        self.write_sources()

    def write_csv(self, name, columns, rows):
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer, delimiter="|", lineterminator="\n")
        writer.writerow(columns)
        writer.writerows(rows)
        (self.inputs / name).write_text(buffer.getvalue(), encoding="utf-8", newline="")

    def write_sources(self, phones=None, addresses=None):
        self.write_csv("TELS-Export.csv", HEADERS["telefones"], [self.phone] if phones is None else phones)
        self.write_csv("ENDS-Export.csv", HEADERS["enderecos"], [self.address] if addresses is None else addresses)

    def fingerprints(self):
        return {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in self.inputs.iterdir() if path.is_file()}

    def query(self, sql, parameters=()):
        with closing(sqlite3.connect(self.output)) as connection:
            return connection.execute(sql, parameters).fetchall()

    def test_physical_text_tables_dedup_preserves_fields_and_originals(self):
        second = self.phone.copy()
        second[4] = "outra nota"
        quoted = self.address.copy()
        quoted[6] = 'RUA|FICTICIA "A"\nOUTRA LINHA'
        self.write_sources([self.phone, self.phone, second], [self.address, self.address, quoted])
        before = self.fingerprints()
        result = import_contacts(self.inputs, self.output, batch_size=1, cache_mib=16)
        self.assertEqual(result["tables"]["telefones"]["rows"], 2)
        self.assertEqual(result["tables"]["enderecos"]["rows"], 2)
        self.assertEqual(result["tables"]["telefones"]["duplicates"], 1)
        self.assertEqual(result["tables"]["enderecos"]["duplicates"], 1)
        self.assertEqual(self.fingerprints(), before)
        with closing(sqlite3.connect(self.output)) as connection:
            for table in ("telefones", "enderecos"):
                kind = connection.execute("SELECT type FROM sqlite_schema WHERE name=?", (table,)).fetchone()[0]
                self.assertEqual(kind, "table")
                info = {row[1]: row[2] for row in connection.execute("PRAGMA table_info(" + table + ")")}
                self.assertTrue(all(info[column].upper() == "TEXT" for column in HEADERS[table]))
            self.assertEqual(connection.execute("SELECT DISTINCT documento,ddd,telefone FROM telefones").fetchall(), [("00000000000", "61", "000000000")])
            self.assertEqual(connection.execute("SELECT DISTINCT cep,bairro FROM enderecos").fetchall(), [("00000000", "")])
            self.assertEqual(set(row[0] for row in connection.execute("SELECT endereco FROM enderecos")), {self.address[6], quoted[6]})
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        self.assertFalse(Path(str(self.output) + ".parcial").exists())

    def test_lookup_queries_use_indexes(self):
        import_contacts(self.inputs, self.output, cache_mib=16)
        lookups = [
            ("telefones", "documento='00000000000'"),
            ("telefones", "ddd='61' AND telefone='000000000'"),
            ("enderecos", "documento='00000000000'"),
            ("enderecos", "cep='00000000'"),
            ("enderecos", "uf='DF' AND cidade='CIDADE FICTICIA'"),
        ]
        for table, where in lookups:
            with self.subTest(table=table, where=where):
                plan = self.query("EXPLAIN QUERY PLAN SELECT * FROM " + table + " WHERE " + where)
                self.assertTrue(any("SEARCH" in row[3] and "INDEX" in row[3] for row in plan), plan)

    def test_existing_unrelated_output_is_never_overwritten(self):
        self.output.parent.mkdir()
        with closing(sqlite3.connect(self.output)) as connection:
            connection.execute("CREATE TABLE importante(valor TEXT)")
            connection.commit()
        before = self.output.read_bytes()
        with self.assertRaises(ContactImportError):
            import_contacts(self.inputs, self.output)
        self.assertEqual(self.output.read_bytes(), before)

    def test_completed_rerun_does_not_rewrite_database(self):
        import_contacts(self.inputs, self.output, cache_mib=16)
        before = self.output.read_bytes()
        result = import_contacts(self.inputs, self.output, cache_mib=16)
        self.assertEqual(result["tables"]["telefones"]["rows"], 1)
        self.assertEqual(self.output.read_bytes(), before)

    def test_incorrect_column_count_keeps_sources_and_unpublished_output(self):
        self.write_csv("TELS-Export.csv", HEADERS["telefones"], [self.phone + ["PRIVATE_EXTRA_FIELD"]])
        before = self.fingerprints()
        with self.assertRaises(ContactImportError) as caught:
            import_contacts(self.inputs, self.output, cache_mib=16)
        self.assertNotIn("PRIVATE_EXTRA_FIELD", str(caught.exception))
        self.assertEqual(self.fingerprints(), before)
        self.assertFalse(self.output.exists())

    def test_wrong_header_refuses_import(self):
        self.write_csv("ENDS-Export.csv", list(reversed(HEADERS["enderecos"])), [self.address])
        with self.assertRaises(ContactImportError):
            import_contacts(self.inputs, self.output, cache_mib=16)
        self.assertFalse(self.output.exists())

    def test_output_inside_source_folder_is_refused(self):
        with self.assertRaises(ContactImportError):
            import_contacts(self.inputs, self.inputs / "contatos.sqlite", cache_mib=16)

    def test_row_hash_includes_every_field_exactly(self):
        import_contacts(self.inputs, self.output, cache_mib=16)
        expected = json.dumps(dict(zip(HEADERS["telefones"], self.phone)), ensure_ascii=False,
                              sort_keys=True, separators=(",", ":")).encode("utf-8")
        self.assertEqual(self.query("SELECT hash FROM telefones"), [(hashlib.sha256(expected).digest(),)])

    def test_interrupted_load_resumes_checkpoint_without_duplicate_stage_rows(self):
        phones = []
        for number in range(4):
            row = self.phone.copy()
            row[4] = "nota " + str(number)
            phones.append(row)
        self.write_sources(phones + phones[:1], [self.address])

        def interrupt(event):
            if event["stage"] == "rows_loaded" and event["table"] == "telefones" and event["rows"] == 2:
                raise RuntimeError("interrupcao simulada")

        with self.assertRaisesRegex(RuntimeError, "interrupcao simulada"):
            import_contacts(self.inputs, self.output, batch_size=2, cache_mib=16, progress=interrupt)
        self.assertFalse(self.output.exists())
        stage = Path(str(self.output) + ".work") / "stage.sqlite"
        with closing(sqlite3.connect(stage)) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM telefones").fetchone()[0], 2)
            self.assertEqual(connection.execute("SELECT name FROM sqlite_schema WHERE type='index' AND tbl_name='telefones'").fetchall(), [])
        events = []
        result = import_contacts(self.inputs, self.output, batch_size=1, cache_mib=16, progress=events.append)
        self.assertEqual(result["tables"]["telefones"], {"rows": 4, "source_rows": 5, "duplicates": 1})
        with closing(sqlite3.connect(stage)) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM telefones").fetchone()[0], 5)
        self.assertTrue(all(event["rows"] >= 3 for event in events if event["stage"] == "rows_loaded" and event["table"] == "telefones"))

    def test_changed_source_refuses_resume_and_preserves_partial_work(self):
        def interrupt(event):
            if event["stage"] == "rows_loaded":
                raise RuntimeError("interrupcao simulada")

        with self.assertRaises(RuntimeError):
            import_contacts(self.inputs, self.output, batch_size=1, cache_mib=16, progress=interrupt)
        path = self.inputs / "TELS-Export.csv"
        path.write_bytes(path.read_bytes() + b"\n")
        with self.assertRaises(ContactImportError):
            import_contacts(self.inputs, self.output, cache_mib=16)
        self.assertFalse(self.output.exists())

    def test_interrupted_indexing_resumes_built_tables_without_recopy(self):
        def interrupt(event):
            if event["stage"] == "index_built":
                raise RuntimeError("indice interrompido")

        with self.assertRaisesRegex(RuntimeError, "indice interrompido"):
            import_contacts(self.inputs, self.output, cache_mib=16, progress=interrupt)
        partial = Path(str(self.output) + ".parcial")
        self.assertTrue(partial.exists())
        events = []
        result = import_contacts(self.inputs, self.output, cache_mib=16, progress=events.append)
        self.assertEqual(result["tables"]["telefones"]["rows"], 1)
        self.assertFalse(any(event["stage"] == "deduplicating" for event in events))

    def test_corrupted_partial_fields_fail_verification_and_keep_sources(self):
        def interrupt(event):
            if event["stage"] == "table_built" and event["table"] == "enderecos":
                raise RuntimeError("copia interrompida")

        before = self.fingerprints()
        with self.assertRaises(RuntimeError):
            import_contacts(self.inputs, self.output, cache_mib=16, progress=interrupt)
        partial = Path(str(self.output) + ".parcial")
        with closing(sqlite3.connect(partial)) as connection:
            connection.execute("UPDATE telefones SET documento='00000000001'")
            connection.commit()
        with self.assertRaises(ContactImportError):
            import_contacts(self.inputs, self.output, cache_mib=16)
        self.assertFalse(self.output.exists())
        self.assertTrue(partial.exists())
        self.assertEqual(self.fingerprints(), before)

    def test_hash_collision_refuses_publication_instead_of_losing_a_record(self):
        second = self.phone.copy()
        second[4] = "registro diferente"
        self.write_sources([self.phone, second])
        before = self.fingerprints()
        with patch.object(importer.hashlib, "sha256", return_value=SimpleNamespace(digest=lambda: b"x" * 32)):
            with self.assertRaisesRegex(ContactImportError, "[Cc]olis"):
                import_contacts(self.inputs, self.output, cache_mib=16)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.fingerprints(), before)
        partial = Path(str(self.output) + ".parcial")
        with closing(sqlite3.connect(partial)) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM telefones").fetchone()[0], 2)

    def test_cli_can_import_and_return_a_queryable_portable_database(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "importar_contatos.py"
        completed = subprocess.run([sys.executable, str(script), "--folder", str(self.inputs),
                                    "--output", str(self.output), "--cache-mib", "16", "--batch-size", "1"],
                                   capture_output=True, text=True, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        events = [json.loads(line) for line in completed.stdout.splitlines()]
        self.assertEqual(events[-1]["stage"], "complete")
        self.assertEqual(events[-1]["tables"]["telefones"]["rows"], 1)
        self.assertEqual(self.query("SELECT documento,ddd,telefone FROM telefones"), [("00000000000", "61", "000000000")])

    def test_hot_stage_journal_is_recovered_after_abrupt_process_death(self):
        second = self.phone.copy()
        second[4] = "segunda nota"
        self.write_sources([self.phone, second])

        def interrupt(event):
            if event["stage"] == "rows_loaded" and event["table"] == "telefones":
                raise RuntimeError("parada apos checkpoint")

        with self.assertRaises(RuntimeError):
            import_contacts(self.inputs, self.output, batch_size=1, cache_mib=16, progress=interrupt)
        stage = Path(str(self.output) + ".work") / "stage.sqlite"
        code = '''import os,sqlite3,sys
connection=sqlite3.connect(sys.argv[1],isolation_level=None)
connection.execute('PRAGMA cache_size=1')
connection.execute('BEGIN IMMEDIATE')
connection.execute("UPDATE _contatos_fontes SET linhas=999999,cookie='999999'")
connection.execute('CREATE TABLE spill(valor BLOB)')
connection.executemany('INSERT INTO spill VALUES (?)', [(b'x'*8000,)]*80)
os._exit(9)
'''
        child = subprocess.run([sys.executable, "-c", code, str(stage)], capture_output=True, check=False)
        self.assertEqual(child.returncode, 9, child.stderr)
        self.assertTrue(Path(str(stage) + "-journal").exists())
        result = import_contacts(self.inputs, self.output, batch_size=1, cache_mib=16)
        self.assertEqual(result["tables"]["telefones"], {"rows": 2, "source_rows": 2, "duplicates": 0})
        with closing(sqlite3.connect(stage)) as connection:
            self.assertIsNone(connection.execute("SELECT name FROM sqlite_schema WHERE name='spill'").fetchone())
            self.assertEqual(connection.execute("SELECT linhas FROM _contatos_fontes WHERE tabela='telefones'").fetchone()[0], 2)
        expected = {tuple(self.phone), tuple(second)}
        columns = ",".join(HEADERS["telefones"])
        self.assertEqual(set(self.query("SELECT " + columns + " FROM telefones")), expected)

    def test_default_verification_avoids_random_integrity_check_and_explicit_full_runs_it(self):
        original_connect = sqlite3.connect
        for full_check in (False, True):
            with self.subTest(full_check=full_check):
                statements = []

                def traced_connect(*args, **kwargs):
                    connection = original_connect(*args, **kwargs)
                    connection.set_trace_callback(statements.append)
                    return connection

                output = self.output.with_name("full.sqlite" if full_check else "quick.sqlite")
                with patch.object(importer.sqlite3, "connect", side_effect=traced_connect):
                    import_contacts(self.inputs, output, cache_mib=16, full_check=full_check)
                pragmas = [statement.upper() for statement in statements if statement.lstrip().upper().startswith("PRAGMA")]
                self.assertTrue(any("QUICK_CHECK" in statement for statement in pragmas))
                self.assertEqual(any("INTEGRITY_CHECK" in statement for statement in pragmas), full_check)
                verified_indexes = [statement.upper() for statement in statements if "INDEXED BY" in statement.upper()]
                self.assertEqual(len(verified_indexes), len(importer.INDEXES))
                self.assertTrue(all("SUM(1)" in statement for statement in verified_indexes))

    def test_bad_address_encoding_retry_never_reopens_completed_phone_source(self):
        second = self.phone.copy()
        second[4] = "segunda nota"
        self.write_sources([self.phone, second])
        addresses = self.inputs / "ENDS-Export.csv"
        addresses.write_bytes(addresses.read_bytes() + b"PRIVATE_BAD_ADDRESS_ROW\x81\n")
        sources_before = self.fingerprints()
        with self.assertRaises(ContactImportError) as first_error:
            import_contacts(self.inputs, self.output, batch_size=1, cache_mib=16)
        self.assertIn("ENDS-Export.csv", str(first_error.exception))
        self.assertIn("cp1252", str(first_error.exception).lower())
        self.assertNotIn("PRIVATE_BAD_ADDRESS_ROW", str(first_error.exception))
        stage = Path(str(self.output) + ".work") / "stage.sqlite"

        def state():
            with closing(sqlite3.connect(stage)) as connection:
                metadata = connection.execute("SELECT tabela,encoding,cookie,linhas,completo FROM _contatos_fontes ORDER BY tabela").fetchall()
                rows = connection.execute("SELECT * FROM telefones ORDER BY rowid").fetchall()
                return metadata, rows

        before = state()
        metadata = {row[0]: row[1:] for row in before[0]}
        self.assertEqual(metadata["telefones"][0], "utf-8-sig")
        self.assertIsInstance(metadata["telefones"][1], str)
        self.assertEqual(metadata["telefones"][2:], (2, 1))
        self.assertEqual(metadata["enderecos"], (None, None, 0, 0))
        self.assertEqual(len(before[1]), 2)
        original_reader = importer.ContactReader

        def only_address_reader(path, *args, **kwargs):
            self.assertEqual(Path(path).name, "ENDS-Export.csv", "Fonte de telefones completa foi reaberta.")
            return original_reader(path, *args, **kwargs)

        events = []
        with patch.object(importer, "ContactReader", side_effect=only_address_reader):
            with self.assertRaises(ContactImportError) as retry_error:
                import_contacts(self.inputs, self.output, batch_size=1, cache_mib=16, progress=events.append)
        self.assertEqual(str(retry_error.exception), str(first_error.exception))
        self.assertIn({"stage": "source_already_loaded", "table": "telefones", "rows": 2}, events)
        self.assertEqual(state(), before)
        self.assertEqual(self.fingerprints(), sources_before)
        self.assertFalse(self.output.exists())

    def write_latin1_addresses(self):
        first = self.address.copy()
        first[5] = "BAIRRO\x81"
        second = self.address.copy()
        second[6] = "OUTRA RUA FICTICIA"
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer, delimiter="|", lineterminator="\n")
        writer.writerow(HEADERS["enderecos"])
        writer.writerows([first, second])
        (self.inputs / "ENDS-Export.csv").write_bytes(buffer.getvalue().encode("latin-1"))

    def stage_state(self):
        stage = Path(str(self.output) + ".work") / "stage.sqlite"
        with closing(sqlite3.connect(stage)) as connection:
            metadata = connection.execute("SELECT tabela,encoding,cookie,linhas,completo FROM _contatos_fontes ORDER BY tabela").fetchall()
            rows = {table: connection.execute("SELECT * FROM " + table + " ORDER BY rowid").fetchall() for table in HEADERS}
            return metadata, rows

    def fail_address_auto(self):
        self.write_latin1_addresses()
        with self.assertRaisesRegex(ContactImportError, "cp1252"):
            import_contacts(self.inputs, self.output, batch_size=1, cache_mib=16)

    def test_per_file_override_recovers_addresses_and_preserves_completed_phone_hashes(self):
        self.fail_address_auto()
        before = self.stage_state()
        originals = self.fingerprints()
        original_reader = importer.ContactReader

        def address_only(path, *args, **kwargs):
            self.assertEqual(Path(path).name, "ENDS-Export.csv")
            return original_reader(path, *args, **kwargs)

        with patch.object(importer, "ContactReader", side_effect=address_only):
            result = import_contacts(self.inputs, self.output, source_encodings={"enderecos": "latin-1"}, cache_mib=16)
        self.assertEqual(result["tables"]["enderecos"]["rows"], 2)
        self.assertEqual(self.query("SELECT bairro FROM enderecos WHERE bairro<>''"), [("BAIRRO\x81",)])
        self.assertNotIn("\ufffd", "".join(row[0] for row in self.query("SELECT bairro FROM enderecos")))
        self.assertEqual(self.stage_state()[1]["telefones"], before[1]["telefones"])
        self.assertEqual(self.fingerprints(), originals)

    def test_override_persists_and_omission_resumes_with_same_decoder(self):
        self.fail_address_auto()

        def interrupt(event):
            if event["stage"] == "rows_loaded" and event["table"] == "enderecos" and not event["complete"]:
                raise RuntimeError("enderecos interrompidos")

        with self.assertRaises(RuntimeError):
            import_contacts(self.inputs, self.output, source_encodings={"enderecos": "latin-1"},
                            batch_size=1, cache_mib=16, progress=interrupt)
        before = self.stage_state()
        metadata = {row[0]: row[1:] for row in before[0]}
        self.assertEqual(metadata["enderecos"][0], "iso8859-1")
        self.assertEqual(metadata["enderecos"][2:], (1, 0))
        original_reader = importer.ContactReader

        def saved_decoder_only(path, *args, **kwargs):
            self.assertEqual(Path(path).name, "ENDS-Export.csv")
            self.assertEqual(kwargs["encoding"], "iso8859-1")
            return original_reader(path, *args, **kwargs)

        with patch.object(importer, "ContactReader", side_effect=saved_decoder_only):
            result = import_contacts(self.inputs, self.output, batch_size=1, cache_mib=16)
        self.assertEqual(result["tables"]["enderecos"]["source_rows"], 2)
        self.assertEqual(self.query("SELECT bairro FROM enderecos WHERE bairro<>''"), [("BAIRRO\x81",)])
        self.assertEqual(self.stage_state()[1]["telefones"], before[1]["telefones"])

    def test_override_persists_even_when_interrupted_before_opening_source(self):
        self.fail_address_auto()

        def interrupt(event):
            if event["stage"] == "opening_source" and event["table"] == "enderecos":
                raise RuntimeError("parada antes de abrir enderecos")

        with self.assertRaises(RuntimeError):
            import_contacts(self.inputs, self.output, source_encodings={"enderecos": "latin1"},
                            cache_mib=16, progress=interrupt)
        metadata = {row[0]: row[1:] for row in self.stage_state()[0]}
        self.assertEqual(metadata["enderecos"][2:], (0, 0))
        original_reader = importer.ContactReader

        def saved_decoder_only(path, *args, **kwargs):
            self.assertEqual(Path(path).name, "ENDS-Export.csv")
            self.assertEqual(kwargs["encoding"], "iso8859-1")
            return original_reader(path, *args, **kwargs)

        with patch.object(importer, "ContactReader", side_effect=saved_decoder_only):
            result = import_contacts(self.inputs, self.output, cache_mib=16)
        self.assertEqual(result["tables"]["enderecos"]["source_rows"], 2)

    def test_completed_phone_decoder_change_is_refused_without_data_changes(self):
        self.fail_address_auto()
        before = self.stage_state()
        originals = self.fingerprints()
        with self.assertRaises(ContactImportError):
            import_contacts(self.inputs, self.output, source_encodings={"telefones": "latin-1"}, cache_mib=16)
        self.assertEqual(self.stage_state(), before)
        self.assertEqual(self.fingerprints(), originals)

    def test_partially_committed_address_decoder_change_is_refused(self):
        self.fail_address_auto()

        def interrupt(event):
            if event["stage"] == "rows_loaded" and event["table"] == "enderecos":
                raise RuntimeError("enderecos interrompidos")

        with self.assertRaises(RuntimeError):
            import_contacts(self.inputs, self.output, source_encodings={"enderecos": "latin-1"},
                            batch_size=1, cache_mib=16, progress=interrupt)
        before = self.stage_state()
        with self.assertRaises(ContactImportError):
            import_contacts(self.inputs, self.output, source_encodings={"enderecos": "utf-8"}, cache_mib=16)
        self.assertEqual(self.stage_state(), before)

    def test_redundant_canonical_encoding_alias_is_allowed(self):
        self.fail_address_auto()
        result = import_contacts(self.inputs, self.output,
                                 source_encodings={"telefones": "UTF_8_SIG", "enderecos": "latin1"}, cache_mib=16)
        self.assertEqual(result["tables"]["telefones"]["source_rows"], 1)
        before = self.output.read_bytes()
        again = import_contacts(self.inputs, self.output,
                                source_encodings={"telefones": "utf-8-sig", "enderecos": "iso8859_1"}, cache_mib=16)
        self.assertEqual(again, result)
        self.assertEqual(self.output.read_bytes(), before)

    def test_invalid_per_file_encoding_options_are_refused(self):
        for options in ([], "latin1", {"unknown_table": "latin1"}, {"enderecos": ""},
                        {"enderecos": None}, {"enderecos": "codec-that-does-not-exist"}):
            with self.subTest(options=options):
                with self.assertRaises(ContactImportError):
                    import_contacts(self.inputs, self.output, source_encodings=options, cache_mib=16)
        self.assertFalse(self.output.exists())
        self.assertFalse(Path(str(self.output) + ".work").exists())

    def test_decoder_change_after_partial_table_build_is_refused(self):
        self.write_sources(addresses=[])

        def interrupt(event):
            if event["stage"] == "table_built":
                raise RuntimeError("tabela fisica pronta")

        with self.assertRaises(RuntimeError):
            import_contacts(self.inputs, self.output, cache_mib=16, progress=interrupt)
        before = self.stage_state()
        partial = Path(str(self.output) + ".parcial")
        partial_before = partial.read_bytes()
        with self.assertRaises(ContactImportError):
            import_contacts(self.inputs, self.output, source_encodings={"enderecos": "latin-1"}, cache_mib=16)
        self.assertEqual(self.stage_state(), before)
        self.assertEqual(partial.read_bytes(), partial_before)
        self.assertFalse(self.output.exists())

    def test_zero_row_decoder_switch_discards_old_cookie(self):
        self.fail_address_auto()
        stage = Path(str(self.output) + ".work") / "stage.sqlite"
        stale_cookie = str((self.inputs / "ENDS-Export.csv").stat().st_size)
        with closing(sqlite3.connect(stage)) as connection:
            connection.execute("UPDATE _contatos_fontes SET encoding='utf-8',cookie=? WHERE tabela='enderecos'", (stale_cookie,))
            connection.commit()
        result = import_contacts(self.inputs, self.output, source_encodings={"enderecos": "latin1"}, cache_mib=16)
        self.assertEqual(result["tables"]["enderecos"]["source_rows"], 2)
        self.assertEqual(self.query("SELECT bairro FROM enderecos WHERE bairro<>''"), [("BAIRRO\x81",)])

    def test_decoder_switch_checks_actual_rows_even_if_ledger_says_zero(self):
        self.fail_address_auto()

        def interrupt(event):
            if event["stage"] == "rows_loaded" and event["table"] == "enderecos":
                raise RuntimeError("enderecos interrompidos")

        with self.assertRaises(RuntimeError):
            import_contacts(self.inputs, self.output, source_encodings={"enderecos": "latin1"},
                            batch_size=1, cache_mib=16, progress=interrupt)
        stage = Path(str(self.output) + ".work") / "stage.sqlite"
        with closing(sqlite3.connect(stage)) as connection:
            connection.execute("UPDATE _contatos_fontes SET linhas=0 WHERE tabela='enderecos'")
            connection.commit()
        before = self.stage_state()
        self.assertEqual(len(before[1]["enderecos"]), 1)
        with self.assertRaises(ContactImportError):
            import_contacts(self.inputs, self.output, source_encodings={"enderecos": "cp1252"}, cache_mib=16)
        self.assertEqual(self.stage_state(), before)

    def write_mixed_addresses(self):
        legacy = self.address.copy()
        legacy[6] = 'RUA "FICTICIA"\nLEGACY_NAME'
        utf8 = self.address.copy()
        utf8[6] = "RUA ÁGUAS FICTICIAS"
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer, delimiter="|", lineterminator="\n")
        writer.writerow(HEADERS["enderecos"])
        writer.writerows([legacy, utf8])
        raw = buffer.getvalue().encode("utf-8").replace(b"LEGACY_NAME", b"\xc3OZI FICTICIO")
        (self.inputs / "ENDS-Export.csv").write_bytes(raw)
        legacy[6] = legacy[6].replace("LEGACY_NAME", "ÃOZI FICTICIO")
        return [legacy, utf8]

    def test_mixed_override_preserves_valid_utf8_and_only_decodes_invalid_bytes_as_cp1252(self):
        expected = self.write_mixed_addresses()
        originals = self.fingerprints()
        with self.assertRaisesRegex(ContactImportError, "cp1252"):
            import_contacts(self.inputs, self.output, cache_mib=16)
        phones_before = self.stage_state()[1]["telefones"]
        original_reader = importer.ContactReader

        def address_only(path, *args, **kwargs):
            self.assertEqual(Path(path).name, "ENDS-Export.csv")
            return original_reader(path, *args, **kwargs)

        with patch.object(importer, "ContactReader", side_effect=address_only):
            result = import_contacts(self.inputs, self.output,
                                     source_encodings={"enderecos": "utf-8-cp1252"}, cache_mib=16)
        self.assertEqual(result["tables"]["enderecos"]["rows"], 2)
        selected = ",".join(HEADERS["enderecos"])
        self.assertEqual(set(self.query("SELECT " + selected + " FROM enderecos")), {tuple(row) for row in expected})
        expected_hashes = {hashlib.sha256(json.dumps(dict(zip(HEADERS["enderecos"], row)), ensure_ascii=False,
                                                    sort_keys=True, separators=(",", ":")).encode("utf-8")).digest()
                           for row in expected}
        self.assertEqual({row[0] for row in self.query("SELECT hash FROM enderecos")}, expected_hashes)
        self.assertEqual(self.stage_state()[1]["telefones"], phones_before)
        self.assertEqual(self.fingerprints(), originals)

    def test_mixed_override_checkpoint_resumes_quoted_multiline_record_with_saved_decoder(self):
        expected = self.write_mixed_addresses()
        with self.assertRaises(ContactImportError):
            import_contacts(self.inputs, self.output, cache_mib=16)

        def interrupt(event):
            if event["stage"] == "rows_loaded" and event["table"] == "enderecos":
                raise RuntimeError("checkpoint misto confirmado")

        with self.assertRaises(RuntimeError):
            import_contacts(self.inputs, self.output, source_encodings={"enderecos": "utf-8-cp1252"},
                            batch_size=1, cache_mib=16, progress=interrupt)
        before = self.stage_state()
        saved = {row[0]: row[1:] for row in before[0]}["enderecos"]
        self.assertEqual(saved[0], "utf-8-cp1252")
        self.assertEqual(saved[2:], (1, 0))
        original_reader = importer.ContactReader

        def saved_decoder_and_cookie(path, *args, **kwargs):
            self.assertEqual(Path(path).name, "ENDS-Export.csv")
            self.assertEqual(kwargs["encoding"], saved[0])
            self.assertEqual(kwargs["resume_cookie"], saved[1])
            return original_reader(path, *args, **kwargs)

        with patch.object(importer, "ContactReader", side_effect=saved_decoder_and_cookie):
            result = import_contacts(self.inputs, self.output, batch_size=1, cache_mib=16)
        self.assertEqual(result["tables"]["enderecos"], {"rows": 2, "source_rows": 2, "duplicates": 0})
        self.assertEqual(set(self.query("SELECT endereco FROM enderecos")), {(row[6],) for row in expected})
        self.assertEqual(self.stage_state()[1]["telefones"], before[1]["telefones"])

    def test_mixed_override_still_refuses_undefined_isolated_cp1252_byte(self):
        self.fail_address_auto()
        originals = self.fingerprints()
        phones_before = self.stage_state()[1]["telefones"]
        with self.assertRaises(ContactImportError):
            import_contacts(self.inputs, self.output, source_encodings={"enderecos": "utf-8-cp1252"}, cache_mib=16)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.stage_state()[1]["enderecos"], [])
        self.assertEqual(self.stage_state()[1]["telefones"], phones_before)
        self.assertEqual(self.fingerprints(), originals)

    def test_cli_mixed_address_override_resumes_completed_phone_load(self):
        expected = self.write_mixed_addresses()
        with self.assertRaises(ContactImportError):
            import_contacts(self.inputs, self.output, cache_mib=16)
        phones_before = self.stage_state()[1]["telefones"]
        script = Path(__file__).resolve().parents[1] / "scripts" / "importar_contatos.py"
        completed = subprocess.run([sys.executable, str(script), "--folder", str(self.inputs),
                                    "--output", str(self.output), "--cache-mib", "16",
                                    "--enderecos-encoding", "utf-8-cp1252"],
                                   capture_output=True, text=True, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        events = [json.loads(line) for line in completed.stdout.splitlines()]
        self.assertIn({"stage": "source_already_loaded", "table": "telefones", "rows": 1}, events)
        self.assertEqual(events[-1]["stage"], "complete")
        self.assertEqual(events[-1]["tables"]["enderecos"]["rows"], 2)
        self.assertEqual(set(self.query("SELECT endereco FROM enderecos")), {(row[6],) for row in expected})
        self.assertEqual(self.stage_state()[1]["telefones"], phones_before)


if __name__ == "__main__":
    unittest.main()
