"""Physical cleanup preserves every non-filtered occurrence and original file."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from leitor_dados import acervo_clean as clean
from leitor_dados.acervo_browser import AcervoBrowser
from leitor_dados.acervo_index_build import build_acervo_index
from leitor_dados.acervo_search_index import AcervoSearchIndex
from tests import test_acervo_browser as fixtures


class StopCleanup(Exception):
    pass


class AcervoCleanTests(unittest.TestCase):
    setUp = fixtures.AcervoBrowserTests.setUp
    query = fixtures.AcervoBrowserTests.query
    fingerprint = fixtures.AcervoBrowserTests.fingerprint

    @property
    def output(self):
        return self.root / "fictitious-clean.sqlite"

    def prepare(self, **options):
        return clean.clean_acervo(self.database, self.output, cache_mib=16, batch_size=2, **options)

    def output_query(self, sql, parameters=()):
        with closing(sqlite3.connect(self.output)) as connection:
            return connection.execute(sql, parameters).fetchall()

    def summary(self):
        return json.loads(self.output_query("SELECT valor FROM configuracao WHERE chave='limpeza_resumo'")[0][0])

    def remove_four(self):
        for identifier, value in ((1, ""), (3, " Legal Entity Data - Basic "), (4, "—·" * 6000)):
            self.query("UPDATE registros SET dados=? WHERE id=?", (json.dumps({"texto": value}, ensure_ascii=False), identifier))
        self.query("UPDATE registros SET dados=? WHERE id=6", ('{"bloco":1,"bytes":100000}',))

    @staticmethod
    def stop_after_first(event):
        if event["stage"] == "clean_rows_committed":
            raise StopCleanup()

    def test_filters_are_physical_and_dense_ids_keep_original_ids_and_source_ordinals(self):
        self.remove_four()
        before = self.fingerprint()
        events = []
        result = self.prepare(progress=events.append)
        self.assertEqual(result["state"], "complete")
        self.assertEqual((result["source_rows"], result["processed_rows"], result["kept_rows"], result["removed_rows"]), (6, 6, 2, 4))
        self.assertEqual([result[k] for k in ("empty_rows", "title_rows", "separator_rows", "single_binary_rows")], [1, 1, 1, 1])
        self.assertEqual(result["removed_sources"], 2)
        self.assertEqual(self.output_query("SELECT id,fonte_id,ordem,id_original FROM registros ORDER BY id"), [(1, 1, 2, 2), (2, 1, 3, 5)])
        self.assertEqual(self.output_query("SELECT id,linhas FROM fontes ORDER BY id"), [(1, 2)])
        self.assertEqual(AcervoBrowser(self.output).status()["verification"], "recorded")
        self.assertEqual([r["id"] for r in AcervoBrowser(self.output).records(1)["records"]], [1, 2])
        self.assertEqual(self.fingerprint(), before)
        self.assertFalse(any(Path(str(self.database) + s).exists() for s in ("-journal", "-wal", "-shm")))
        self.assertNotIn("PRIVATE ERROR", json.dumps(events))

    def test_duplicates_full_text_and_non_descriptor_binary_are_preserved_byte_for_byte(self):
        table, kind = "FICTITIOUS_TABLE" * 100, "FICTITIOUS_TYPE" * 100
        self.query("UPDATE registros SET tabela_origem=?,tipo=? WHERE id=5", (table, kind))
        originals = self.query("SELECT id,fonte_id,ordem,tabela_origem,tipo,dados,conteudo FROM registros ORDER BY id")
        before = self.fingerprint()
        result = self.prepare()
        copied = self.output_query("SELECT id_original,fonte_id,ordem,tabela_origem,tipo,dados,conteudo FROM registros ORDER BY id")
        self.assertEqual(copied, originals)
        self.assertEqual(copied[0][5], copied[1][5])
        self.assertGreater(len(copied[3][5]), 8192)
        self.assertEqual(copied[-1][-1], b"Z" * 100000)
        self.assertEqual(result["removed_rows"], 0)
        self.assertEqual(self.fingerprint(), before)

    def test_multiblock_sources_and_tabular_descriptor_lookalikes_are_not_removed(self):
        self.query("UPDATE registros SET dados='{" + '"bloco":1,"bytes":100000' + "}' WHERE id=6")
        self.query("UPDATE fontes SET linhas=2 WHERE id=3")
        self.query("INSERT INTO registros VALUES(7,3,2,'','arquivo_bloco','{" + '"bloco":2,"bytes":1' + "}',X'5A')")
        self.query("INSERT INTO lotes(fonte_id,primeiro_id,ultimo_id,linhas,checkpoint) VALUES(3,7,7,1,'{}')")
        self.query("UPDATE registros SET dados='{" + '"bloco":1,"bytes":0' + "}',conteudo=X'' WHERE id=5")
        result = self.prepare()
        self.assertEqual(result["kept_rows"], 7)
        self.assertEqual(result["single_binary_rows"], 0)
        self.assertEqual(self.output_query("SELECT conteudo FROM registros WHERE id_original IN(6,7) ORDER BY id_original"), [(b"Z" * 100000,), (b"Z",)])

    def test_finished_copy_can_be_indexed_and_original_search_index_is_never_reused(self):
        self.remove_four()
        self.prepare()
        index = self.root / "clean-search.sqlite"
        result = build_acervo_index(self.output, index, cache_mib=16, batch_size=2)
        self.assertEqual(result["state"], "ready")
        reader = AcervoSearchIndex(self.output, index)
        self.assertEqual([r["id"] for r in reader.search("00001")["records"]], [2])
        self.assertEqual(reader.search("Legal Entity")["records"], [])
        self.assertEqual(reader.search("FICTITIOUS")["records"][0]["source_id"], 1)

    def test_recleaning_preserves_first_original_provenance(self):
        self.remove_four()
        self.prepare()
        second = self.root / "clean-again.sqlite"
        clean.clean_acervo(self.output, second, cache_mib=16, batch_size=2)
        with closing(sqlite3.connect(second)) as connection:
            self.assertEqual(connection.execute("SELECT id,id_original FROM registros ORDER BY id").fetchall(), [(1, 2), (2, 5)])

    def test_committed_batches_resume_without_rereading_or_duplicating_prefix(self):
        with self.assertRaises(StopCleanup):
            self.prepare(progress=self.stop_after_first)
        self.assertEqual((self.summary()["processed_rows"], self.summary()["kept_rows"]), (2, 2))
        original = clean.AcervoBrowser.copy_batch
        cursors = []
        def tracked(browser, **options):
            cursors.append(options["after_id"])
            return original(browser, **options)
        with patch.object(clean.AcervoBrowser, "copy_batch", tracked):
            result = self.prepare()
        self.assertEqual(cursors, [2, 4])
        self.assertEqual(result["kept_rows"], 6)
        self.assertEqual(self.output_query("SELECT id_original FROM registros ORDER BY id"), [(i,) for i in range(1, 7)])

    def test_transaction_failure_does_not_commit_rows_lots_or_checkpoint(self):
        original = clean.hidden_record_reason
        calls = 0
        def fail_second(*args, **options):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("FICTITIOUS PROCESSING FAILURE")
            return original(*args, **options)
        with patch.object(clean, "hidden_record_reason", fail_second), self.assertRaises(RuntimeError):
            self.prepare()
        self.assertEqual((self.summary()["processed_rows"], self.summary()["kept_rows"]), (0, 0))
        self.assertEqual(self.output_query("SELECT id FROM registros"), [])
        self.assertEqual(self.output_query("SELECT id FROM lotes"), [])
        self.assertEqual(self.prepare()["kept_rows"], 6)

    def test_source_changed_before_commit_rolls_back_destination(self):
        original = clean.hidden_record_reason
        changed = False
        def alter(*args, **options):
            nonlocal changed
            if not changed:
                changed = True
                self.query("UPDATE configuracao SET valor='99' WHERE chave='geracao'")
            return original(*args, **options)
        with patch.object(clean, "hidden_record_reason", alter), self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(self.summary()["processed_rows"], 0)
        self.assertEqual(self.output_query("SELECT id FROM registros"), [])

    def test_target_verification_failure_blocks_completion_and_can_resume_verification_only(self):
        with patch.object(clean, "_verify", side_effect=clean.AcervoCleanError("FICTITIOUS CHECK FAILURE")), self.assertRaises(clean.AcervoCleanError):
            self.prepare()
        self.assertEqual(self.summary()["state"], "verifying")
        self.assertEqual(self.summary()["processed_rows"], 6)
        with patch.object(clean.AcervoBrowser, "copy_batch", side_effect=AssertionError("Source recopied")):
            self.assertEqual(self.prepare()["state"], "complete")

    def test_completed_copy_is_not_recopied_or_rechecked(self):
        first = self.prepare()
        events = []
        with patch.object(clean.AcervoBrowser, "copy_batch", side_effect=AssertionError("Source reread")), \
                patch.object(clean, "_verify", side_effect=AssertionError("Target rechecked")):
            second = self.prepare(progress=events.append)
        self.assertEqual(second, first)
        self.assertEqual(events[-1]["stage"], "clean_already_complete")

    def test_corrupt_original_gaps_are_reported_separately_and_target_remains_partial(self):
        page = self.query("SELECT rootpage FROM sqlite_schema WHERE name='registros'")[0][0]
        size = self.query("PRAGMA page_size")[0][0]
        with self.database.open("r+b") as stream:
            stream.seek((page - 1) * size)
            stream.write(b"\xff")
        before = self.fingerprint()
        result = self.prepare()
        self.assertEqual(result["state"], "partial")
        self.assertEqual((result["processed_rows"], result["kept_rows"], result["removed_rows"], result["unreadable_rows"]), (6, 0, 0, 6))
        self.assertEqual(result["gap_count"], 4)
        self.assertEqual(self.output_query("SELECT primeiro_id,ultimo_id FROM _limpeza_lacunas ORDER BY primeiro_id"), [(1, 2), (3, 4), (5, 5), (6, 6)])
        self.assertEqual(self.output_query("PRAGMA quick_check"), [("ok",)])
        self.assertEqual(AcervoBrowser(self.output).status()["verification"], "unconfirmed")
        self.assertEqual(self.fingerprint(), before)

    def test_all_hidden_and_empty_inputs_finish_with_zero_sources_and_rows(self):
        self.query("UPDATE registros SET dados='{" + '"texto":""' + "}',conteudo=NULL")
        result = self.prepare()
        self.assertEqual((result["state"], result["kept_rows"], result["removed_rows"], result["removed_sources"]), ("complete", 0, 6, 3))
        self.assertEqual(AcervoBrowser(self.output).status()["total_records"], 0)

    def test_counter_tampering_is_rejected_before_continuing(self):
        with self.assertRaises(StopCleanup):
            self.prepare(progress=self.stop_after_first)
        summary = self.summary()
        summary["kept_rows"] = 1
        with closing(sqlite3.connect(self.output)) as connection:
            connection.execute("UPDATE configuracao SET valor=? WHERE chave='limpeza_resumo'", (json.dumps(summary),))
            connection.commit()
        with self.assertRaises(clean.AcervoCleanError):
            self.prepare()

    def test_original_destination_sidecars_and_case_aliases_are_refused_before_creation(self):
        before = {p.name: hashlib.sha256(p.read_bytes()).digest() for p in self.root.iterdir() if p.is_file()}
        for output in (self.database, Path(str(self.database) + "-wal"), Path(str(self.database) + "-SHM")):
            with self.subTest(output=output), self.assertRaises(ValueError):
                clean.clean_acervo(self.database, output, cache_mib=16)
        after = {p.name: hashlib.sha256(p.read_bytes()).digest() for p in self.root.iterdir() if p.is_file()}
        self.assertEqual(after, before)

    def test_unrelated_destination_and_orphan_journal_are_preserved(self):
        self.output.write_bytes(b"FICTITIOUS UNRELATED FILE")
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(self.output.read_bytes(), b"FICTITIOUS UNRELATED FILE")
        self.output.unlink()
        journal = Path(str(self.output) + "-journal")
        journal.write_bytes(b"FICTITIOUS ORPHAN")
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertFalse(self.output.exists())
        self.assertEqual(journal.read_bytes(), b"FICTITIOUS ORPHAN")

    def test_source_changed_after_interruption_refuses_existing_copy(self):
        with self.assertRaises(StopCleanup):
            self.prepare(progress=self.stop_after_first)
        before = self.output.read_bytes()
        self.query("UPDATE configuracao SET valor='2' WHERE chave='geracao'")
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(self.output.read_bytes(), before)

    def test_abrupt_exit_preserves_committed_batch_and_reusable_kernel_lease(self):
        code = """
import os,sys
from leitor_dados.acervo_clean import clean_acervo
def progress(event):
    if event['stage']=='clean_rows_committed':os._exit(73)
clean_acervo(sys.argv[1],sys.argv[2],cache_mib=16,batch_size=2,progress=progress)
"""
        result = subprocess.run([sys.executable, "-c", code, str(self.database), str(self.output)], capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 73, result.stderr)
        self.assertEqual(self.summary()["processed_rows"], 2)
        self.assertEqual(self.prepare()["kept_rows"], 6)

    def test_second_writer_cannot_enter_live_cleanup(self):
        seen = []
        def progress(event):
            if event["stage"] == "clean_rows_committed" and not seen:
                with self.assertRaises(ValueError):
                    self.prepare()
                seen.append(True)
        self.prepare(progress=progress)
        self.assertEqual(seen, [True])

    def test_hot_delete_journal_after_real_midtransaction_exit_resumes_owned_copy(self):
        self.query("UPDATE registros SET conteudo=? WHERE id=1", (b"F" * (2 * 1024**2),))
        before = self.fingerprint()
        code = """
import os, sqlite3, sys
from unittest.mock import patch
from leitor_dados import acervo_clean as clean
original=sqlite3.connect
class CrashConnection(sqlite3.Connection):
    def executemany(self,sql,parameters):
        if sql.startswith('INSERT INTO registros('):
            self.execute('PRAGMA cache_size=2')
            self.execute('PRAGMA cache_spill=ON')
            result=super().executemany(sql,parameters)
            os._exit(74)
        return super().executemany(sql,parameters)
def connect(*args,**options):
    return original(*args,**options,factory=CrashConnection)
with patch.object(clean.sqlite3,'connect',side_effect=connect):
    clean.clean_acervo(sys.argv[1],sys.argv[2],cache_mib=16,batch_size=2)
"""
        result = subprocess.run([sys.executable, "-c", code, str(self.database), str(self.output)], capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 74, result.stderr)
        journal = Path(str(self.output) + "-journal")
        self.assertTrue(journal.exists())
        self.assertGreater(journal.stat().st_size, 0)
        result = self.prepare()
        self.assertEqual((result["state"], result["kept_rows"]), ("complete", 6))
        self.assertEqual(self.output_query("SELECT id_original FROM registros ORDER BY id"), [(i,) for i in range(1, 7)])
        self.assertEqual(self.output_query("SELECT length(conteudo) FROM registros WHERE id_original=1"), [(2 * 1024**2,)])
        self.assertEqual(self.fingerprint(), before)

    def test_changed_output_inode_and_unexpected_trigger_are_refused(self):
        with self.assertRaises(StopCleanup):
            self.prepare(progress=self.stop_after_first)
        with closing(sqlite3.connect(self.output)) as connection:
            connection.execute("CREATE TRIGGER unexpected AFTER INSERT ON registros BEGIN SELECT 1; END")
            connection.commit()
        with self.assertRaises(clean.AcervoCleanError):
            self.prepare()
        with closing(sqlite3.connect(self.output)) as connection:
            connection.execute("DROP TRIGGER unexpected")
            connection.commit()
        previous = self.root / "owned-copy-old.sqlite"
        self.output.rename(previous)
        self.output.write_bytes(previous.read_bytes())
        with self.assertRaises(clean.AcervoCleanError):
            self.prepare()

    def test_invalid_configuration_is_rejected_without_creating_output(self):
        for options in ({"cache_mib": True}, {"cache_mib": 0}, {"batch_size": 0}, {"batch_size": 200001}, {"batch_mib": 257}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                clean.clean_acervo(self.database, self.output, **options)
        self.assertFalse(self.output.exists())

    def test_unrelated_existing_lease_file_is_never_truncated_or_reinterpreted(self):
        lease = Path(str(self.output) + ".build.lock")
        for value in (b"FICTITIOUS USER FILE", b"X", b"0PRIVATE NONJSON", b'0{"policy":"unrelated"}'):
            with self.subTest(value=value):
                lease.write_bytes(value)
                with self.assertRaises(clean.AcervoCleanError):
                    self.prepare()
                self.assertEqual(lease.read_bytes(), value)
                self.assertFalse(self.output.exists())

    def test_partial_clean_ancestry_or_malformed_summary_cannot_be_relabelled_complete(self):
        page = self.query("SELECT rootpage FROM sqlite_schema WHERE name='registros'")[0][0]
        size = self.query("PRAGMA page_size")[0][0]
        with self.database.open("r+b") as stream:
            stream.seek((page - 1) * size)
            stream.write(b"\xff")
        self.assertEqual(self.prepare()["state"], "partial")
        index = self.root / "partial-search.sqlite"
        build_acervo_index(self.output, index, cache_mib=16)
        before_source, before_index = self.output.read_bytes(), index.read_bytes()
        new_output = self.root / "must-not-be-created.sqlite"
        with self.assertRaises(clean.AcervoCleanError) as caught:
            clean.clean_acervo(self.output, new_output, cache_mib=16)
        self.assertIn("banco original", str(caught.exception))
        self.assertFalse(new_output.exists())
        self.assertFalse(Path(str(new_output) + ".build.lock").exists())
        self.assertEqual(self.output.read_bytes(), before_source)
        self.assertEqual(index.read_bytes(), before_index)
        with closing(sqlite3.connect(self.output)) as connection:
            connection.execute("UPDATE configuracao SET valor=? WHERE chave='limpeza_resumo'", ('{"state":"complete","unreadable_rows":"invalid"}',))
            connection.commit()
        with self.assertRaises(clean.AcervoCleanError):
            clean.clean_acervo(self.output, new_output, cache_mib=16)
        self.assertFalse(new_output.exists())
        healthy_empty = {key: 0 for key in clean._COUNTERS}
        healthy_empty["state"] = "complete"
        for phase, state in (("copying", "complete"), ("verifying", "complete"),
                             ("complete", "copying"), ("complete", "verifying")):
            with self.subTest(phase=phase, state=state), closing(sqlite3.connect(self.output)) as connection:
                connection.execute("UPDATE configuracao SET valor=? WHERE chave='limpeza_resumo'",
                                   (json.dumps(dict(healthy_empty, state=state)),))
                connection.execute("UPDATE configuracao SET valor=? WHERE chave='limpeza_fase'", (phase,))
                connection.commit()
                with self.assertRaises(clean.AcervoCleanError):
                    clean.clean_acervo(self.output, new_output, cache_mib=16)
                self.assertFalse(new_output.exists())


if __name__ == "__main__":
    unittest.main()
