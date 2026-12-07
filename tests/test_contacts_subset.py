from contextlib import closing
import csv
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from leitor_dados import contacts_subset as subset
from leitor_dados.contacts_import import HEADERS, import_contacts
from leitor_dados.contacts_subset import ContactSubsetError, export_contacts


class ContactSubsetTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.inputs = self.root / "csvs-ficticios"
        self.inputs.mkdir()
        self.imported = self.root / "original.sqlite"
        self.source = Path(str(self.imported) + ".work") / "stage.sqlite"
        self.output = self.root / "recorte" / "Contatos_DF.sqlite"
        self.pending = Path(str(self.output) + ".parcial")

    def phone(self, document="00000000001", ddd="61", number="000000001"):
        return ["F", document, ddd, number, "", "A", "2026-01-01", "0", "0", "0", "0"]

    def address(self, document="00000000002", uf="DF", street='RUA|FICTICIA "A"\nOUTRA LINHA'):
        return ["F", document, "00000000", uf, "CIDADE FICTICIA", "", street, "-00.0", "000.0", "2026-01-01"]

    def build(self, phones=None, addresses=None):
        phones = ([self.phone(), self.phone(number="000000002"), self.phone(),
                   self.phone("00000000002", "11", "000006100"), self.phone("00000000003", "061"),
                   self.phone("00000000004", "161"), self.phone("00000000005", "61 ")]
                  if phones is None else phones)
        addresses = ([self.address(), self.address(street="OUTRA RUA FICTICIA"), self.address(),
                      self.address("00000000001", "SP"), self.address("00000000003", "DFX")]
                     if addresses is None else addresses)
        for name, columns, rows in (("TELS-Export.csv", HEADERS["telefones"], phones),
                                    ("ENDS-Export.csv", HEADERS["enderecos"], addresses)):
            with (self.inputs / name).open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream, delimiter="|", lineterminator="\n")
                writer.writerow(columns)
                writer.writerows(rows)

        def keep_loaded_stage(event):
            if event["stage"] == "deduplicating":
                raise RuntimeError("fonte completa preservada para recorte")

        with self.assertRaises(RuntimeError):
            import_contacts(self.inputs, self.imported, cache_mib=16, progress=keep_loaded_stage)
        with closing(sqlite3.connect(self.source)) as connection:
            self.assertEqual(connection.execute("SELECT valor FROM _contatos_meta WHERE chave='estado'").fetchone()[0], "loaded")
        return phones, addresses

    def query(self, sql, parameters=()):
        with closing(sqlite3.connect(self.output)) as connection:
            return connection.execute(sql, parameters).fetchall()

    def interrupt(self, event):
        if event["stage"] == "subset_committed":
            raise RuntimeError("recorte interrompido apos checkpoint")

    def test_independent_filters_dedup_complete_text_fields_and_source_unchanged(self):
        phones, addresses = self.build()
        before = hashlib.sha256(self.source.read_bytes()).digest()
        result = export_contacts(self.source, self.output, batch_ids=2, cache_mib=16)
        self.assertEqual(result["tables"]["telefones"]["rows"], 2)
        self.assertEqual(result["tables"]["enderecos"]["rows"], 2)
        self.assertEqual(result["tables"]["telefones"]["duplicates"], 1)
        self.assertEqual(result["tables"]["enderecos"]["duplicates"], 1)
        self.assertEqual(self.query("SELECT DISTINCT documento FROM telefones"), [("00000000001",)])
        self.assertEqual(self.query("SELECT DISTINCT documento FROM enderecos"), [("00000000002",)])
        for table, expected in (("telefones", phones[:2]), ("enderecos", addresses[:2])):
            selected = ",".join(HEADERS[table])
            self.assertEqual(set(self.query("SELECT " + selected + " FROM " + table)), {tuple(row) for row in expected})
            expected_hashes = {hashlib.sha256(json.dumps(dict(zip(HEADERS[table], row)), ensure_ascii=False,
                                                        sort_keys=True, separators=(",", ":")).encode("utf-8")).digest()
                               for row in expected}
            self.assertEqual({row[0] for row in self.query("SELECT hash FROM " + table)}, expected_hashes)
            info = {row[1]: row[2] for row in self.query("PRAGMA table_info(" + table + ")")}
            self.assertTrue(all(info[column].upper() == "TEXT" for column in HEADERS[table]))
            self.assertEqual(self.query("SELECT type FROM sqlite_schema WHERE name=?", (table,)), [("table",)])
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).digest(), before)
        self.assertFalse(self.pending.exists())

    def test_portable_copy_is_queryable_after_removing_original_source(self):
        self.build()
        export_contacts(self.source, self.output, cache_mib=16)
        copied = self.root / "outro-computador.sqlite"
        shutil.copy2(self.output, copied)
        self.source.unlink()
        self.output.unlink()
        with closing(sqlite3.connect(copied.as_uri() + "?mode=ro", uri=True)) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM telefones").fetchone()[0], 2)
            self.assertEqual(connection.execute("SELECT DISTINCT cep,bairro,latitude,longitude FROM enderecos").fetchall(),
                             [("00000000", "", "-00.0", "000.0")])

    def test_indexes_support_phone_address_queries_and_join_with_another_database(self):
        self.build()
        export_contacts(self.source, self.output, cache_mib=16)
        for table, condition, name in (("telefones", "ddd='61' AND telefone='000000001'", "idx_telefones_ddd_telefone"),
                                        ("enderecos", "cep='00000000'", "idx_enderecos_cep"),
                                        ("enderecos", "uf='DF' AND cidade='CIDADE FICTICIA'", "idx_enderecos_uf_cidade")):
            plan = self.query("EXPLAIN QUERY PLAN SELECT * FROM " + table + " WHERE " + condition)
            self.assertTrue(any(name in row[3] and "SEARCH" in row[3] for row in plan), plan)
        benefits = self.root / "DF.sqlite"
        with closing(sqlite3.connect(benefits)) as connection:
            connection.execute("CREATE TABLE registros_uf(cpf TEXT PRIMARY KEY,valor TEXT)")
            connection.executemany("INSERT INTO registros_uf VALUES (?,?)", [("00000000001", "600,00"), ("00000000002", "1200,00")])
            connection.commit()
        with closing(sqlite3.connect(self.output.as_uri() + "?mode=ro", uri=True)) as connection:
            connection.execute("ATTACH DATABASE ? AS auxilio", (benefits.as_uri() + "?mode=ro",))
            statement = "SELECT p.telefone,a.valor FROM auxilio.registros_uf a JOIN telefones p ON p.documento=a.cpf WHERE a.cpf='00000000001' ORDER BY p.telefone"
            self.assertEqual(connection.execute(statement).fetchall(), [("000000001", "600,00"), ("000000002", "600,00")])
            plan = connection.execute("EXPLAIN QUERY PLAN " + statement).fetchall()
            self.assertTrue(any("idx_telefones_documento" in row[3] for row in plan), plan)

    def test_resume_checkpoint_does_not_duplicate_selected_stage_rows(self):
        self.build()
        with self.assertRaises(RuntimeError):
            export_contacts(self.source, self.output, batch_ids=2, cache_mib=16, progress=self.interrupt)
        stage = Path(str(self.output) + ".work") / "stage.sqlite"
        with closing(sqlite3.connect(stage)) as connection:
            previous = connection.execute("SELECT ultimo_rowid FROM _recorte_progresso WHERE tabela='telefones'").fetchone()[0]
        self.assertEqual(previous, 2)
        events = []
        result = export_contacts(self.source, self.output, batch_ids=1, cache_mib=16, progress=events.append)
        self.assertEqual(result["tables"]["telefones"]["rows"], 2)
        self.assertEqual(result["tables"]["telefones"]["duplicates"], 1)
        with closing(sqlite3.connect(stage)) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM telefones").fetchone()[0], 3)
        checkpoints = [event["ultimo_rowid"] for event in events if event["stage"] == "subset_committed" and event["table"] == "telefones"]
        self.assertTrue(checkpoints)
        self.assertTrue(all(position > previous for position in checkpoints))
        scans = [event["de"] for event in events if event["stage"] == "subset_scanning" and event["table"] == "telefones"]
        self.assertTrue(scans)
        self.assertTrue(all(position > previous for position in scans))

    def test_actual_source_batch_queries_use_rowid_range_searches_instead_of_full_scans(self):
        self.build()
        statements = []
        original_connect = sqlite3.connect

        def traced_connect(*args, **kwargs):
            connection = original_connect(*args, **kwargs)
            if str(args[0]).startswith(self.source.as_uri()):
                connection.set_trace_callback(statements.append)
            return connection

        with patch.object(subset.sqlite3, "connect", side_effect=traced_connect):
            export_contacts(self.source, self.output, batch_ids=2, cache_mib=16)
        batches = [statement for statement in statements
                   if " NOT INDEXED WHERE rowid>" in statement and " ORDER BY rowid" in statement]
        self.assertTrue(batches)
        self.assertTrue(any('FROM "telefones"' in statement for statement in batches))
        self.assertTrue(any('FROM "enderecos"' in statement for statement in batches))
        with closing(original_connect(self.source.as_uri() + "?mode=ro", uri=True)) as connection:
            for statement in batches:
                plan = connection.execute("EXPLAIN QUERY PLAN " + statement).fetchall()
                self.assertTrue(any("SEARCH" in row[3] and "INTEGER PRIMARY KEY" in row[3] and "rowid" in row[3]
                                    for row in plan), plan)
                self.assertFalse(any(row[3].startswith("SCAN ") for row in plan), plan)

    def test_payload_budget_checkpoints_mid_range_without_skipping_or_repeating_records(self):
        phones, addresses = self.build()
        budget = max(len(json.dumps(dict(zip(HEADERS[table], row)), ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode("utf-8")) + 32
                     for table, rows in (("telefones", phones), ("enderecos", addresses)) for row in rows) + 1
        events = []
        with patch.object(subset, "BATCH_BYTES", budget):
            result = export_contacts(self.source, self.output, batch_ids=100, cache_mib=16, progress=events.append)
        for table in HEADERS:
            self.assertEqual(result["tables"][table]["rows"], 2)
            self.assertEqual(result["tables"][table]["source_rows"], 3)
            self.assertEqual(result["tables"][table]["duplicates"], 1)
        phone_checkpoints = [event["ultimo_rowid"] for event in events
                             if event["stage"] == "subset_committed" and event["table"] == "telefones"]
        self.assertGreater(len(phone_checkpoints), 1)
        self.assertLess(phone_checkpoints[0], len(phones))

    def test_hot_export_stage_journal_recovers_previous_atomic_checkpoint(self):
        self.build()
        with self.assertRaises(RuntimeError):
            export_contacts(self.source, self.output, batch_ids=2, cache_mib=16, progress=self.interrupt)
        stage = Path(str(self.output) + ".work") / "stage.sqlite"
        code = '''import os,sqlite3,sys
connection=sqlite3.connect(sys.argv[1],isolation_level=None)
connection.execute('PRAGMA cache_size=1')
connection.execute('BEGIN IMMEDIATE')
connection.execute("UPDATE _recorte_progresso SET ultimo_rowid=0,candidatos=0 WHERE tabela='telefones'")
connection.execute('CREATE TABLE spill(valor BLOB)')
connection.executemany('INSERT INTO spill VALUES (?)', [(b'x'*8000,)]*80)
os._exit(9)
'''
        child = subprocess.run([sys.executable, "-c", code, str(stage)], capture_output=True, check=False)
        self.assertEqual(child.returncode, 9, child.stderr)
        self.assertTrue(Path(str(stage) + "-journal").exists())
        result = export_contacts(self.source, self.output, batch_ids=2, cache_mib=16)
        self.assertEqual(result["tables"]["telefones"]["rows"], 2)
        with closing(sqlite3.connect(stage)) as connection:
            self.assertIsNone(connection.execute("SELECT name FROM sqlite_schema WHERE name='spill'").fetchone())

    def test_foreign_existing_output_is_preserved(self):
        self.build()
        self.output.parent.mkdir()
        with closing(sqlite3.connect(self.output)) as connection:
            connection.execute("CREATE TABLE importante(valor TEXT)")
            connection.commit()
        before = self.output.read_bytes()
        with self.assertRaises(ContactSubsetError):
            export_contacts(self.source, self.output, cache_mib=16)
        self.assertEqual(self.output.read_bytes(), before)

    def test_changed_source_or_filter_cannot_resume_same_output(self):
        self.build()
        with self.assertRaises(RuntimeError):
            export_contacts(self.source, self.output, batch_ids=2, cache_mib=16, progress=self.interrupt)
        with self.assertRaises(ContactSubsetError):
            export_contacts(self.source, self.output, ddd="11", cache_mib=16)
        with closing(sqlite3.connect(self.source)) as connection:
            connection.execute("INSERT INTO _contatos_meta VALUES ('teste','fonte alterada')")
            connection.commit()
        with self.assertRaises(ContactSubsetError):
            export_contacts(self.source, self.output, cache_mib=16)
        self.assertFalse(self.output.exists())

    def test_incomplete_source_is_refused(self):
        self.build()
        with closing(sqlite3.connect(self.source)) as connection:
            connection.execute("UPDATE _contatos_fontes SET completo=0 WHERE tabela='enderecos'")
            connection.commit()
        with self.assertRaises(ContactSubsetError):
            export_contacts(self.source, self.output, cache_mib=16)
        self.assertFalse(self.output.exists())

    def test_source_journal_is_refused_without_recovery_or_deletion(self):
        self.build()
        before = self.source.read_bytes()
        journal = Path(str(self.source) + "-journal")
        journal.write_bytes(b"journal ficticio preservado")
        with self.assertRaises(ContactSubsetError):
            export_contacts(self.source, self.output, cache_mib=16)
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(journal.read_bytes(), b"journal ficticio preservado")

    def test_corrupt_matching_hash_prevents_publication(self):
        self.build()
        with closing(sqlite3.connect(self.source)) as connection:
            connection.execute("UPDATE telefones SET hash=zeroblob(32) WHERE rowid=1")
            connection.commit()
        before = self.source.read_bytes()
        with self.assertRaises(ContactSubsetError):
            export_contacts(self.source, self.output, cache_mib=16)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.source.read_bytes(), before)

    def test_empty_filter_result_still_creates_complete_portable_tables(self):
        self.build()
        result = export_contacts(self.source, self.output, ddd="31", uf="AC", cache_mib=16)
        self.assertEqual(result["tables"]["telefones"]["rows"], 0)
        self.assertEqual(result["tables"]["enderecos"]["rows"], 0)
        self.assertEqual(self.query("SELECT count(*) FROM telefones"), [(0,)])
        self.assertEqual(self.query("SELECT count(*) FROM enderecos"), [(0,)])

    def test_completed_export_is_not_rebuilt(self):
        self.build()
        first = export_contacts(self.source, self.output, cache_mib=16)
        before = self.output.read_bytes()
        self.assertEqual(export_contacts(self.source, self.output, cache_mib=16), first)
        self.assertEqual(self.output.read_bytes(), before)

    def test_verified_final_contact_database_can_also_be_exported_read_only(self):
        self.build()
        import_contacts(self.inputs, self.imported, cache_mib=16)
        completed = self.root / "fonte-final" / "origem.sqlite"
        completed.parent.mkdir()
        shutil.copy2(self.imported, completed)
        before = hashlib.sha256(completed.read_bytes()).digest()
        result = export_contacts(completed, self.output, cache_mib=16)
        self.assertEqual(result["tables"]["telefones"]["rows"], 2)
        self.assertEqual(result["tables"]["enderecos"]["rows"], 2)
        self.assertEqual(hashlib.sha256(completed.read_bytes()).digest(), before)

    def test_cli_exports_queryable_phone_and_address_tables(self):
        self.build()
        script = Path(__file__).resolve().parents[1] / "scripts" / "exportar_contatos.py"
        child = subprocess.run([sys.executable, str(script), "--source", str(self.source), "--output", str(self.output),
                                "--ddd", "61", "--uf", "DF", "--cache-mib", "16", "--batch-ids", "2"],
                               capture_output=True, text=True, check=False)
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertEqual(self.query("SELECT count(*) FROM telefones"), [(2,)])
        self.assertEqual(self.query("SELECT count(*) FROM enderecos"), [(2,)])


if __name__ == "__main__":
    unittest.main()
