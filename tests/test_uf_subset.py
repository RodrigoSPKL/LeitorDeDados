from contextlib import closing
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

from leitor_dados.consolidate import consolidate
from leitor_dados import uf_subset as subset
from leitor_dados.uf_subset import SubsetError, export_uf


class UFSubsetTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.inputs = self.root / "Lote # ficticio"
        self.inputs.mkdir()
        self.source = self.inputs / (self.inputs.name + ".sqlite")
        self.output = self.root / "consultas" / "DF.sqlite"
        self.pending = self.output.with_name(".DF.sqlite.parcial")

    def line(self, uf="DF", code="001", *, name='PESSOA "FICTICIA"', extra=False):
        fields = ["EMERGENCIAL", code, "00000000000", name, "202004", uf, "0000000", "CIDADE FICTICIA",
                  "00000000000", "-2", "", "Nao se aplica", "EXTRA CADUN", "1a", "Nao ha", "600,00"]
        if extra:
            fields.append("extra")
        return "|".join(fields)

    def build(self, lines=None):
        lines = lines or [self.line(), self.line("SP", "002"), self.line("DF", "003")]
        (self.inputs / "entrada.txt").write_text("\n".join(lines), encoding="utf-8")
        consolidate(self.inputs)

    def interrupt(self, event):
        if event["stage"] == "subset_committed":
            raise SubsetError("interrupcao simulada")

    def test_only_df_complete_fields_indexes_and_original_unchanged(self):
        self.build()
        before = hashlib.sha256(self.source.read_bytes()).digest()
        summary = export_uf(self.source, self.output, batch_ids=2)
        self.assertEqual(summary["registros"], 2)
        self.assertEqual(before, hashlib.sha256(self.source.read_bytes()).digest())
        with closing(sqlite3.connect(self.output)) as connection:
            self.assertEqual(connection.execute("SELECT DISTINCT uf FROM registros_uf").fetchall(), [("DF",)])
            self.assertEqual(connection.execute("SELECT DISTINCT cpf,campo11,valor FROM registros_uf").fetchall(), [("00000000000", "", "600,00")])
            plan = list(connection.execute("EXPLAIN QUERY PLAN SELECT nome FROM registros_uf WHERE cpf='00000000000'"))
            self.assertTrue(any("idx_registros_uf_cpf" in row[3] for row in plan))
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "delete")
            self.assertEqual(connection.execute("SELECT valor FROM configuracao WHERE chave='estado'").fetchone()[0], "concluido")
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE registros_uf SET uf='SP'")
        self.assertFalse(self.pending.exists())
        self.assertNotIn(str(self.source).encode(), self.output.read_bytes())

    def test_portable_copy_opens_without_original_database(self):
        self.build()
        export_uf(self.source, self.output)
        copied = self.root / "outro-local.sqlite"
        shutil.copy2(self.output, copied)
        self.source.unlink()
        with closing(sqlite3.connect(copied.as_uri() + "?mode=ro", uri=True)) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM registros_uf").fetchone()[0], 2)
            self.assertEqual(connection.execute("SELECT nome FROM registros_uf WHERE cpf='00000000000' LIMIT 1").fetchone()[0], 'PESSOA "FICTICIA"')

    def test_false_positive_other_field_dfx_and_different_width_are_excluded(self):
        self.build([self.line(), self.line("SP", "002", name="DF"), self.line("DFX", "003"), self.line("DF", "004", extra=True), "a|DF|b"])
        self.assertEqual(export_uf(self.source, self.output)["registros"], 1)

    def test_repeated_person_different_records_are_preserved(self):
        self.build([self.line("DF", "001"), self.line("DF", "002"), self.line("DF", "001")])
        self.assertEqual(export_uf(self.source, self.output)["registros"], 2)

    def test_checkpoint_resumes_without_restarting_ranges(self):
        self.build()
        with self.assertRaises(SubsetError):
            export_uf(self.source, self.output, batch_ids=1, progress=self.interrupt)
        self.assertFalse(self.output.exists())
        with closing(sqlite3.connect(self.pending)) as connection:
            previous = int(connection.execute("SELECT valor FROM configuracao WHERE chave='ultimo_id'").fetchone()[0])
        events = []
        self.assertEqual(export_uf(self.source, self.output, batch_ids=2, progress=events.append)["registros"], 2)
        self.assertEqual(next(event["ultimo_id"] for event in events if event["stage"] == "subset_started"), previous)
        self.assertTrue(all(event["de"] > previous for event in events if event["stage"] == "scanning_ids"))

    def test_hot_partial_journal_is_recovered_and_checkpoint_preserved(self):
        self.build()
        with self.assertRaises(SubsetError):
            export_uf(self.source, self.output, batch_ids=1, progress=self.interrupt)
        code = '''import os,sqlite3,sys
c=sqlite3.connect(sys.argv[1],isolation_level=None)
c.execute('PRAGMA cache_size=1')
c.execute('BEGIN IMMEDIATE')
c.execute("UPDATE configuracao SET valor='999999' WHERE chave='registros'")
c.execute('CREATE TABLE spill(x)')
c.executemany('INSERT INTO spill VALUES (?)', [('x'*8000,)]*50)
os._exit(9)
'''
        child = subprocess.run([sys.executable, "-c", code, str(self.pending)], capture_output=True, check=False)
        self.assertEqual(child.returncode, 9, child.stderr)
        self.assertEqual(export_uf(self.source, self.output, batch_ids=1)["registros"], 2)
        with closing(sqlite3.connect(self.output)) as connection:
            self.assertIsNone(connection.execute("SELECT name FROM sqlite_schema WHERE name='spill'").fetchone())

    def test_source_changes_or_different_uf_do_not_overwrite_partial(self):
        self.build()
        with self.assertRaises(SubsetError):
            export_uf(self.source, self.output, batch_ids=1, progress=self.interrupt)
        with self.assertRaises(SubsetError):
            export_uf(self.source, self.output, uf="SP")
        with closing(sqlite3.connect(self.source)) as connection:
            connection.execute("INSERT INTO configuracao VALUES ('teste','mudou')")
            connection.commit()
        with self.assertRaises(SubsetError):
            export_uf(self.source, self.output)
        self.assertFalse(self.output.exists())

    def test_already_complete_does_not_rebuild(self):
        self.build()
        export_uf(self.source, self.output)
        before = self.output.read_bytes()
        self.assertTrue(export_uf(self.source, self.output)["ja_concluido"])
        self.assertEqual(before, self.output.read_bytes())

    def test_existing_unrelated_output_is_preserved(self):
        self.build()
        self.output.parent.mkdir()
        with closing(sqlite3.connect(self.output)) as connection:
            connection.execute("CREATE TABLE importante(id)")
            connection.commit()
        before = self.output.read_bytes()
        with self.assertRaises(SubsetError):
            export_uf(self.source, self.output)
        self.assertEqual(before, self.output.read_bytes())

    def test_incomplete_source_is_refused(self):
        self.build()
        with closing(sqlite3.connect(self.source)) as connection:
            connection.execute("UPDATE fontes SET completo=0")
            connection.commit()
        with self.assertRaisesRegex(SubsetError, "fontes incompletas"):
            export_uf(self.source, self.output)

    def test_corrupt_matching_record_does_not_publish(self):
        self.build()
        with closing(sqlite3.connect(self.source)) as connection:
            connection.execute("UPDATE registros SET hash=zeroblob(32) WHERE id=(SELECT min(id) FROM registros WHERE instr(dados,'|DF|')>0)")
            connection.commit()
        with self.assertRaisesRegex(SubsetError, "Hash ou origem"):
            export_uf(self.source, self.output)
        self.assertFalse(self.output.exists())

    def test_verification_failure_retains_partial_for_retry(self):
        self.build()
        with patch.object(subset, "_verify", side_effect=SubsetError("falha simulada")):
            with self.assertRaises(SubsetError):
                export_uf(self.source, self.output)
        self.assertFalse(self.output.exists())
        self.assertEqual(export_uf(self.source, self.output)["registros"], 2)

    def test_output_inside_source_folder_is_refused(self):
        self.build()
        with self.assertRaisesRegex(SubsetError, "fora da pasta"):
            export_uf(self.source, self.inputs / "DF.sqlite")

    def test_source_sidecar_and_legacy_layout_are_refused(self):
        self.build()
        sidecar = Path(str(self.source) + "-journal")
        sidecar.write_bytes(b"fixture")
        with self.assertRaisesRegex(SubsetError, "journal/WAL"):
            export_uf(self.source, self.output)
        sidecar.unlink()
        with closing(sqlite3.connect(self.source)) as connection:
            connection.executescript('''CREATE TABLE antigo(hash BLOB PRIMARY KEY,dados TEXT,fonte_id INTEGER,tabela_origem TEXT) WITHOUT ROWID;
                INSERT INTO antigo SELECT hash,dados,fonte_id,tabela_origem FROM registros;
                DROP TABLE registros; ALTER TABLE antigo RENAME TO registros;''')
        with self.assertRaisesRegex(SubsetError, "estrutura com id"):
            export_uf(self.source, self.output)

    def test_process_lock_cannot_be_acquired_twice(self):
        lock = self.root / "output.lock"
        with subset._lock(lock):
            with self.assertRaises(SubsetError):
                with subset._lock(lock):
                    pass
        with subset._lock(lock):
            pass

    def test_empty_subset_is_complete_and_contains_no_other_state(self):
        self.build([self.line("SP")])
        self.assertEqual(export_uf(self.source, self.output)["registros"], 0)
        with closing(sqlite3.connect(self.output)) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM fontes").fetchone()[0], 0)

    def test_cli_runs_without_extra_dependencies(self):
        self.build()
        script = Path(__file__).resolve().parents[1] / "scripts" / "exportar_uf.py"
        result = subprocess.run([sys.executable, str(script), "--source", str(self.source), "--output", str(self.output), "--batch-ids", "1"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout.splitlines()[-1])
        self.assertEqual(summary["stage"], "complete")
        self.assertEqual(summary["registros"], 2)
        self.assertNotIn('PESSOA', result.stdout)


if __name__ == "__main__":
    unittest.main()
