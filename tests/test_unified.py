from collections import defaultdict
from contextlib import closing
import csv
import hashlib
from itertools import product
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from leitor_dados.consolidate import consolidate
from leitor_dados.contacts_import import HEADERS, import_contacts
from leitor_dados.contacts_subset import export_contacts
from leitor_dados.uf_subset import FIELDS, export_uf
from leitor_dados import unified as unified_module
from leitor_dados.unified import UnificationError, unify_databases
from leitor_dados.unified_schema import LINEAGE, OUTPUT_COLUMNS, OUTPUT_TYPES, SOURCE_FIELDS, SOURCE_KEYS, TARGET_MAPS
from leitor_dados.unified_sources import UnifiedSources


class UnifiedTests(unittest.TestCase):
    A = "00000000001"
    B = "00000000002"
    C = "00000000003"
    D = "00000000004"
    E = "00000000005"
    ZERO = "00000000000"
    PUNCTUATED = "000.000.000-06"
    DIGITS = "00000000006"
    SPACED = " 00000000001 "

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.auxilio = self.root / "auxilio-df" / "DF.sqlite"
        self.contatos = self.root / "contatos-df" / "Contatos_DF.sqlite"
        self.output = self.root / "unificada" / "DF_completo.sqlite"

    def aux(self, document, code):
        return "|".join(["EMERGENCIAL", code, document, "PESSOA FICTÍCIA " + code, "202004", "DF",
                         "0000000", "CIDADE FICTICIA", "00000000000", "-2", "", "Nao se aplica",
                         "EXTRA CADUN", "1a", "Nao ha", "600,00"])

    def phone(self, document, number):
        return ["F", document, "61", number, "", "A", "2026-01-01", "0", "0", "0", "1"]

    def address(self, document, street):
        return ["F", document, "00000000", "DF", "CIDADE FICTICIA", "", street, "-00.0", "000.0", "2026-01-01"]

    def build(self, *, aux_rows=None, phones=None, addresses=None):
        if aux_rows is None:
            aux_rows = [self.aux(self.A, "001"), self.aux(self.A, "002"), self.aux(self.B, "003"),
                        self.aux("", "004"), self.aux(" ", "005"), self.aux(self.ZERO, "006"),
                        self.aux(self.PUNCTUATED, "007")]
        if phones is None:
            phones = [self.phone(self.A, "000000001"), self.phone(self.A, "000000002"),
                      self.phone(self.C, "000000003"), self.phone(self.E, "000000004"),
                      self.phone("", "000000005"), self.phone(" ", "000000006"),
                      self.phone(self.ZERO, "000000007"), self.phone(self.PUNCTUATED, "000000008"),
                      self.phone(self.SPACED, "000000009")]
        if addresses is None:
            addresses = [self.address(self.A, 'RUA|FICTICIA "A"\nLINHA DOIS'), self.address(self.A, "RUA FICTICIA B"),
                         self.address(self.A, "RUA FICTICIA C"), self.address(self.D, "RUA FICTICIA D"),
                         self.address(self.E, "RUA FICTICIA E1"), self.address(self.E, "RUA FICTICIA E2"),
                         self.address("", "RUA FICTICIA VAZIO"), self.address("  ", "RUA FICTICIA ESPACO"),
                         self.address(self.ZERO, "RUA FICTICIA ZERO"), self.address(self.DIGITS, "RUA FICTICIA DIGITOS")]
        aux_folder = self.root / "auxilio-original"
        aux_folder.mkdir()
        (aux_folder / "entrada.txt").write_text("\n".join(aux_rows), encoding="utf-8")
        consolidate(aux_folder)
        export_uf(aux_folder / "auxilio-original.sqlite", self.auxilio, cache_mib=16)
        contact_folder = self.root / "csvs-contatos"
        contact_folder.mkdir()
        for name, columns, rows in (("TELS-Export.csv", HEADERS["telefones"], phones),
                                    ("ENDS-Export.csv", HEADERS["enderecos"], addresses)):
            with (contact_folder / name).open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream, delimiter="|", lineterminator="\n")
                writer.writerow(columns)
                writer.writerows(rows)
        complete_contacts = self.root / "contatos-originais" / "contatos.sqlite"
        import_contacts(contact_folder, complete_contacts, cache_mib=16)
        export_contacts(complete_contacts, self.contatos, cache_mib=16)
        return self.source_records()

    def source_records(self):
        records = {}
        with closing(sqlite3.connect(self.auxilio)) as connection:
            connection.row_factory = sqlite3.Row
            columns = ",".join('a."' + column + '"' for column in SOURCE_FIELDS["auxilio"] if column != "arquivo_origem")
            records["auxilio"] = {row["source_id"]: dict(row) for row in connection.execute(
                "SELECT a.id AS source_id," + columns + ",f.arquivo AS arquivo_origem FROM registros_uf a JOIN fontes f ON f.id=a.fonte_id")}
        with closing(sqlite3.connect(self.contatos)) as connection:
            connection.row_factory = sqlite3.Row
            for role in ("telefones", "enderecos"):
                records[role] = {row["source_id"]: dict(row) for row in connection.execute(
                    "SELECT rowid AS source_id," + ",".join(SOURCE_FIELDS[role]) + " FROM " + role)}
        return records

    def oracle(self, records):
        grouped = {role: defaultdict(list) for role in LINEAGE}
        expected = set()
        for role, source in records.items():
            position = tuple(LINEAGE).index(role)
            for source_id, record in source.items():
                key = record[SOURCE_KEYS[role]]
                if key.strip():
                    grouped[role][key].append(source_id)
                else:
                    triple = [None, None, None]
                    triple[position] = source_id
                    expected.add(tuple(triple))
        all_keys = set().union(*(mapping for mapping in grouped.values()))
        for key in all_keys:
            expected.update(product(*(grouped[role].get(key, [None]) for role in LINEAGE)))
        return expected

    def source_hashes(self):
        return tuple(hashlib.sha256(path.read_bytes()).digest() for path in (self.auxilio, self.contatos))

    def query(self, statement, parameters=()):
        with closing(sqlite3.connect(self.output)) as connection:
            return connection.execute(statement, parameters).fetchall()

    def stop_after_commit(self, event):
        if event["stage"] == "unified_committed":
            raise RuntimeError("unificacao interrompida apos checkpoint")

    def test_exact_full_outer_combinations_all_fields_hashes_and_unchanged_sources(self):
        sources = self.build()
        before = self.source_hashes()
        result = unify_databases(self.auxilio, self.contatos, self.output, batch_ids=2, cache_mib=16)
        self.assertEqual(result["rows"], 27)
        self.assertEqual(self.query("SELECT count(*) FROM registros WHERE documento=?", (self.A,)), [(12,)])
        columns = ",".join(OUTPUT_COLUMNS)
        output = self.query("SELECT hash," + columns + " FROM registros")
        actual_triples = set()
        for digest, *values in output:
            row = dict(zip(OUTPUT_COLUMNS, values))
            actual_triples.add(tuple(row[column] for column in LINEAGE.values()))
            for role, mapping in TARGET_MAPS.items():
                source_id = row[LINEAGE[role]]
                for original, target in mapping.items():
                    expected = sources[role][source_id][original] if source_id is not None else None
                    self.assertEqual(row[target], expected, (role, original, source_id))
                if source_id is not None:
                    self.assertEqual(row["documento"], sources[role][source_id][SOURCE_KEYS[role]])
            payload = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
            self.assertEqual(digest, hashlib.sha256(payload).digest())
        self.assertEqual(len(output), len(actual_triples))
        self.assertEqual(actual_triples, self.oracle(sources))
        self.assertEqual(self.source_hashes(), before)
        self.assertEqual(self.query("SELECT DISTINCT auxilio_arquivo_origem FROM registros WHERE auxilio_id IS NOT NULL"), [("entrada.txt",)])
        for (payload,) in self.query("SELECT auxilio_dados_original FROM registros WHERE auxilio_id IS NOT NULL"):
            self.assertIn("texto", json.loads(payload))
        info = {row[1]: row[2] for row in self.query("PRAGMA table_info(registros)")}
        self.assertTrue(all(info[name] == OUTPUT_TYPES[name] for name in OUTPUT_COLUMNS))
        self.assertEqual(self.query("SELECT type FROM sqlite_schema WHERE name='registros'"), [("table",)])

    def test_blank_keys_do_not_match_and_missing_sources_are_null(self):
        self.build()
        unify_databases(self.auxilio, self.contatos, self.output, cache_mib=16)
        blanks = self.query("SELECT documento,auxilio_id,telefone_id,endereco_id FROM registros WHERE trim(documento)=''")
        self.assertEqual(len(blanks), 6)
        self.assertTrue(all(sum(value is not None for value in row[1:]) == 1 for row in blanks))
        self.assertEqual(self.query("SELECT telefone,nome,bairro FROM registros WHERE documento=?", (self.B,)), [(None, "PESSOA FICTÍCIA 003", None)])
        self.assertEqual(self.query("SELECT telefone_fone_nota,nome,bairro FROM registros WHERE documento=?", (self.C,)), [("", None, None)])
        self.assertEqual(self.query("SELECT bairro,nome,telefone FROM registros WHERE documento=?", (self.D,)), [("", None, None)])
        self.assertEqual(self.query("SELECT count(*) FROM registros WHERE documento=?", (self.ZERO,)), [(1,)])
        self.assertEqual(self.query("SELECT count(*) FROM registros WHERE documento=?", (self.PUNCTUATED,)), [(1,)])
        self.assertEqual(self.query("SELECT auxilio_id,telefone_id FROM registros WHERE documento=?", (self.DIGITS,)), [(None, None)])
        self.assertEqual(self.query("SELECT auxilio_id,endereco_id FROM registros WHERE documento=?", (self.SPACED,)), [(None, None)])

    def test_plan_is_exact_uses_covering_indexes_and_creates_no_output(self):
        self.build()
        before = self.source_hashes()
        statements = []
        original_connect = sqlite3.connect

        def traced_connect(*args, **kwargs):
            connection = original_connect(*args, **kwargs)
            connection.set_trace_callback(statements.append)
            return connection

        with patch.object(unified_module.sqlite3, "connect", side_effect=traced_connect):
            plan = unify_databases(self.auxilio, self.contatos, self.output, plan_only=True, cache_mib=16)
        self.assertEqual(plan["expected_rows"], 27)
        self.assertEqual(plan["documents"], 9)
        self.assertEqual(plan["source_rows"], {"auxilio": 7, "telefones": 9, "enderecos": 10})
        self.assertEqual(plan["blank_rows"], {"auxilio": 2, "telefones": 2, "enderecos": 2})
        self.assertEqual(plan["max_rows_per_document"], 12)
        self.assertEqual(plan["all_zero_documents"], 1)
        self.assertFalse(self.output.parent.exists())
        self.assertEqual(self.source_hashes(), before)
        groups = [statement for statement in statements if statement.lstrip().upper().startswith("SELECT") and "GROUP BY" in statement]
        self.assertEqual(len(groups), 3)
        self.assertTrue(all("INDEXED BY" in statement for statement in groups))
        payload_queries = [statement for statement in statements
                           if statement.lstrip().upper().startswith("SELECT")
                           and any('FROM "' + table + '"' in statement for table in ("registros_uf", "telefones", "enderecos"))]
        self.assertTrue(all("GROUP BY" in statement
                            or statement.startswith(('SELECT "id"', 'SELECT "rowid"')) and "LIMIT 1" in statement
                            for statement in payload_queries), payload_queries)
        with UnifiedSources(self.auxilio, self.contatos) as sources:
            for statement in groups:
                connection = sources.connections["auxilio" if '"registros_uf"' in statement else "contatos"]
                explain = connection.execute("EXPLAIN QUERY PLAN " + statement).fetchall()
                self.assertTrue(any("USING COVERING INDEX" in row[3] for row in explain), explain)
                self.assertFalse(any("TEMP B-TREE" in row[3] for row in explain), explain)

    def test_document_lookup_uses_index_without_unique_cpf_or_hash_constraints(self):
        self.build()
        unify_databases(self.auxilio, self.contatos, self.output, cache_mib=16)
        plan = self.query("EXPLAIN QUERY PLAN SELECT nome,telefone,endereco FROM registros WHERE documento=?", (self.A,))
        self.assertTrue(any("SEARCH" in row[3] and "INDEX" in row[3] for row in plan), plan)
        for index in self.query("PRAGMA index_list(registros)"):
            if index[2]:
                columns = tuple(row[0] for row in self.query("SELECT name FROM pragma_index_info(?) ORDER BY seqno", (index[1],)))
                self.assertNotIn(columns, (("documento",), ("hash",)))

    def test_native_outer_branches_seek_anchor_ranges_and_join_key_indexes_without_materializing(self):
        self.build()
        unify_databases(self.auxilio, self.contatos, self.output, cache_mib=16)
        stage = Path(str(self.output) + ".work") / "stage.sqlite"
        ddl = self.query("SELECT sql FROM sqlite_schema WHERE name='registros'")[0][0]
        hash_function = Mock(side_effect=AssertionError("EXPLAIN nao deve avaliar linhas ou hashes"))
        expectations = {
            "auxilio": ("a", ("idx_p_key", "idx_e_key")),
            "telefones": ("p", ("idx_a_key", "idx_e_key")),
            "enderecos": ("e", ("idx_a_key", "idx_p_key")),
        }
        with closing(sqlite3.connect(":memory:", uri=True)) as connection:
            connection.execute(ddl)
            connection.create_function("unified_hash", -1, hash_function, deterministic=True)
            connection.execute("ATTACH DATABASE ? AS raw", (stage.as_uri() + "?mode=ro",))
            for role, (anchor, indexes) in expectations.items():
                with self.subTest(branch=role):
                    plan = connection.execute("EXPLAIN QUERY PLAN " + unified_module._branch(role), (0, 100)).fetchall()
                    details = [row[3] for row in plan]
                    self.assertTrue(any(row.startswith("SEARCH " + anchor + " ") and "INTEGER PRIMARY KEY" in row
                                        and "rowid" in row for row in details), details)
                    for index in indexes:
                        self.assertTrue(any(row.startswith("SEARCH ") and index in row for row in details), details)
                    self.assertFalse(any(row.startswith("SCAN ") for row in details), details)
            hash_function.assert_not_called()
            self.assertEqual(connection.execute("SELECT count(*) FROM registros").fetchone()[0], 0)

    def test_portable_copy_remains_complete_after_original_sources_are_removed(self):
        self.build()
        unify_databases(self.auxilio, self.contatos, self.output, cache_mib=16)
        portable = self.root / "copiado.sqlite"
        shutil.copy2(self.output, portable)
        self.auxilio.unlink()
        self.contatos.unlink()
        self.output.unlink()
        with closing(sqlite3.connect(portable.as_uri() + "?mode=ro", uri=True)) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM registros").fetchone()[0], 27)
            self.assertEqual(connection.execute("SELECT count(*) FROM registros WHERE documento=?", (self.A,)).fetchone()[0], 12)
            self.assertEqual(connection.execute("SELECT DISTINCT cep,bairro FROM registros WHERE endereco_id IS NOT NULL").fetchall(), [("00000000", "")])

    def test_checkpoint_resume_retains_every_combination_once(self):
        records = self.build()
        with self.assertRaises(RuntimeError):
            unify_databases(self.auxilio, self.contatos, self.output, batch_ids=1, cache_mib=16, progress=self.stop_after_commit)
        partial = Path(str(self.output) + ".parcial")
        with closing(sqlite3.connect(partial)) as connection:
            previous = connection.execute("SELECT ultimo_rowid FROM _unified_progress WHERE branch='auxilio'").fetchone()[0]
        events = []
        result = unify_databases(self.auxilio, self.contatos, self.output, batch_ids=2, cache_mib=16, progress=events.append)
        self.assertEqual(result["rows"], 27)
        self.assertEqual(set(self.query("SELECT auxilio_id,telefone_id,endereco_id FROM registros")), self.oracle(records))
        commits = [event["ultimo_rowid"] for event in events if event["stage"] == "unified_committed" and event["branch"] == "auxilio"]
        self.assertTrue(commits)
        self.assertTrue(all(position > previous for position in commits))

    def test_hot_partial_journal_recovers_combination_rows_and_checkpoint_together(self):
        records = self.build()
        with self.assertRaises(RuntimeError):
            unify_databases(self.auxilio, self.contatos, self.output, batch_ids=1, cache_mib=16, progress=self.stop_after_commit)
        partial = Path(str(self.output) + ".parcial")
        code = '''import os,sqlite3,sys
connection=sqlite3.connect(sys.argv[1],isolation_level=None)
connection.execute('PRAGMA cache_size=1')
connection.execute('BEGIN IMMEDIATE')
connection.execute("UPDATE _unified_progress SET ultimo_rowid=0,linhas=0 WHERE branch='auxilio'")
connection.execute('CREATE TABLE spill(valor BLOB)')
connection.executemany('INSERT INTO spill VALUES (?)', [(b'x'*8000,)]*80)
os._exit(9)
'''
        child = subprocess.run([sys.executable, "-c", code, str(partial)], capture_output=True, check=False)
        self.assertEqual(child.returncode, 9, child.stderr)
        self.assertTrue(Path(str(partial) + "-journal").exists())
        result = unify_databases(self.auxilio, self.contatos, self.output, cache_mib=16)
        self.assertEqual(result["rows"], 27)
        self.assertEqual(set(self.query("SELECT auxilio_id,telefone_id,endereco_id FROM registros")), self.oracle(records))
        self.assertEqual(self.query("SELECT name FROM sqlite_schema WHERE name='spill'"), [])

    def test_maximum_row_budget_refuses_build_before_creating_output(self):
        self.build()
        before = self.source_hashes()
        with self.assertRaises(UnificationError):
            unify_databases(self.auxilio, self.contatos, self.output, max_rows=26, cache_mib=16)
        self.assertFalse(self.output.parent.exists())
        self.assertEqual(self.source_hashes(), before)

    def test_foreign_existing_output_is_preserved(self):
        self.build()
        self.output.parent.mkdir()
        with closing(sqlite3.connect(self.output)) as connection:
            connection.execute("CREATE TABLE importante(valor TEXT)")
            connection.commit()
        before = self.output.read_bytes()
        with self.assertRaises(UnificationError):
            unify_databases(self.auxilio, self.contatos, self.output, cache_mib=16)
        self.assertEqual(self.output.read_bytes(), before)

    def test_changed_source_cannot_resume_old_partial(self):
        self.build()
        with self.assertRaises(RuntimeError):
            unify_databases(self.auxilio, self.contatos, self.output, batch_ids=1, cache_mib=16, progress=self.stop_after_commit)
        with closing(sqlite3.connect(self.contatos)) as connection:
            connection.execute("INSERT INTO _contatos_meta VALUES ('teste','origem alterada')")
            connection.commit()
        with self.assertRaises(UnificationError):
            unify_databases(self.auxilio, self.contatos, self.output, cache_mib=16)
        self.assertFalse(self.output.exists())

    def test_modified_verified_stage_cannot_resume_even_when_original_sources_are_unchanged(self):
        self.build()
        sources_before = self.source_hashes()
        with self.assertRaises(RuntimeError):
            unify_databases(self.auxilio, self.contatos, self.output, batch_ids=1,
                            cache_mib=16, progress=self.stop_after_commit)
        partial = Path(str(self.output) + ".parcial")
        with closing(sqlite3.connect(partial)) as connection:
            rows_before = connection.execute("SELECT id,hash,telefone FROM registros ORDER BY id").fetchall()
        stage = Path(str(self.output) + ".work") / "stage.sqlite"
        with closing(sqlite3.connect(stage)) as connection:
            connection.execute("UPDATE p SET telefone='999999999' WHERE rowid=1")
            connection.commit()
        self.assertEqual(self.source_hashes(), sources_before)
        with self.assertRaises(UnificationError):
            unify_databases(self.auxilio, self.contatos, self.output, cache_mib=16)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.source_hashes(), sources_before)
        with closing(sqlite3.connect(partial)) as connection:
            self.assertEqual(connection.execute("SELECT id,hash,telefone FROM registros ORDER BY id").fetchall(), rows_before)

    def test_modified_stage_before_first_materialized_row_is_reverified_on_resume(self):
        self.build()
        sources_before = self.source_hashes()

        def pause_before_materialization(event):
            if event["stage"] == "unified_size_estimate":
                raise RuntimeError("pausa com preparacao pronta")

        with self.assertRaisesRegex(RuntimeError, "pausa com preparacao pronta"):
            unify_databases(self.auxilio, self.contatos, self.output, cache_mib=16,
                            progress=pause_before_materialization)
        self.assertFalse(self.output.exists())
        partial = Path(str(self.output) + ".parcial")
        if partial.exists():
            with closing(sqlite3.connect(partial)) as connection:
                self.assertEqual(connection.execute("SELECT count(*) FROM registros").fetchone()[0], 0)
        stage = Path(str(self.output) + ".work") / "stage.sqlite"
        with closing(sqlite3.connect(stage)) as connection:
            digest_before = connection.execute("SELECT source_hash FROM p WHERE rowid=1").fetchone()[0]
            connection.execute("UPDATE p SET telefone='999999999' WHERE rowid=1")
            connection.commit()
            self.assertEqual(connection.execute("SELECT source_hash FROM p WHERE rowid=1").fetchone()[0], digest_before)
        self.assertEqual(self.source_hashes(), sources_before)
        with self.assertRaises(UnificationError):
            unify_databases(self.auxilio, self.contatos, self.output, cache_mib=16)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.source_hashes(), sources_before)

    def test_corrupt_source_record_hash_prevents_publication(self):
        self.build()
        with closing(sqlite3.connect(self.contatos)) as connection:
            connection.execute("UPDATE telefones SET hash=zeroblob(32) WHERE rowid=1")
            connection.commit()
        before = self.source_hashes()
        with self.assertRaises(UnificationError):
            unify_databases(self.auxilio, self.contatos, self.output, cache_mib=16)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.source_hashes(), before)

    def test_pending_source_journal_is_preserved_and_rejected_before_output_creation(self):
        self.build()
        before = self.source_hashes()
        journal = Path(str(self.contatos) + "-journal")
        journal.write_bytes(b"journal ficticio que nao deve ser removido")
        with self.assertRaises(UnificationError):
            unify_databases(self.auxilio, self.contatos, self.output, cache_mib=16)
        self.assertFalse(self.output.parent.exists())
        self.assertEqual(self.source_hashes(), before)
        self.assertEqual(journal.read_bytes(), b"journal ficticio que nao deve ser removido")

    def test_completed_export_is_not_rebuilt(self):
        self.build()
        unify_databases(self.auxilio, self.contatos, self.output, cache_mib=16)
        before = self.output.read_bytes()
        result = unify_databases(self.auxilio, self.contatos, self.output, cache_mib=16)
        self.assertEqual(result["rows"], 27)
        self.assertEqual(self.output.read_bytes(), before)

    def test_empty_sources_produce_an_empty_complete_physical_table(self):
        self.build(aux_rows=[], phones=[], addresses=[])
        plan = unify_databases(self.auxilio, self.contatos, self.output, plan_only=True, cache_mib=16)
        self.assertEqual(plan["expected_rows"], 0)
        self.assertFalse(self.output.parent.exists())
        result = unify_databases(self.auxilio, self.contatos, self.output, cache_mib=16)
        self.assertEqual(result["rows"], 0)
        self.assertEqual(self.query("SELECT count(*) FROM registros"), [(0,)])

    def test_cli_plans_without_outputs_then_builds_physical_table(self):
        self.build()
        script = Path(__file__).resolve().parents[1] / "scripts" / "unificar_bases.py"
        arguments = [sys.executable, str(script), "--auxilio", str(self.auxilio), "--contatos", str(self.contatos),
                     "--output", str(self.output), "--batch-ids", "2", "--cache-mib", "16"]
        planned = subprocess.run(arguments + ["--planejar"], capture_output=True, text=True, check=False)
        self.assertEqual(planned.returncode, 0, planned.stderr)
        self.assertFalse(self.output.parent.exists())
        events = [json.loads(line) for line in planned.stdout.splitlines()]
        self.assertEqual(next(event["expected_rows"] for event in events if event["stage"] == "unified_plan"), 27)
        built = subprocess.run(arguments, capture_output=True, text=True, check=False)
        self.assertEqual(built.returncode, 0, built.stderr)
        self.assertEqual(self.query("SELECT count(*) FROM registros"), [(27,)])


if __name__ == "__main__":
    unittest.main()
