from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from leitor_dados.portal_search import (build_portal_index, PortalSearch, PortalError,
                                       PortalUnavailable, PortalCursorError, validate_filters)
from leitor_dados.unified import unify_databases
from leitor_dados import portal_search as portal_module
from tests import test_unified as fixture_module


class PortalSearchTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture_module.UnifiedTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.build(
            aux_rows=[self.fixture.aux(self.fixture.A, "001"), self.fixture.aux(self.fixture.A, "002"),
                      self.fixture.aux(self.fixture.B, "003")],
            phones=[self.fixture.phone(self.fixture.A, "000000001"), self.fixture.phone(self.fixture.A, "000000002"),
                    self.fixture.phone(self.fixture.C, "000000003")],
            addresses=[self.fixture.address(self.fixture.A, "QD FLORES CONJ FICTICIO"),
                       self.fixture.address(self.fixture.A, "AV ÁGUAS CLARAS"),
                       self.fixture.address(self.fixture.D, "R FICTICIA")])
        unify_databases(self.fixture.auxilio, self.fixture.contatos, self.fixture.output, cache_mib=16)
        self.source = self.fixture.output
        self.index = self.fixture.root / "portal" / "Busca.sqlite"
        self.search = PortalSearch(self.index, self.source)

    def build(self, **options):
        return build_portal_index(self.source, self.index, cache_mib=16, batch_size=2, **options)

    def test_index_deduplicates_lineage_preserves_source_and_hydrates_every_field(self):
        before = hashlib.sha256(self.source.read_bytes()).digest()
        result = self.build()
        self.assertEqual(result["indexed_documents"], 4)
        self.assertEqual(result["indexed_records"], 9)
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).digest(), before)
        person = self.search.person(self.fixture.A)
        self.assertEqual(person["documento"], self.fixture.A)
        self.assertEqual(person["counts"], {"telefones": 2, "enderecos": 2, "auxilios": 2})
        self.assertEqual(len(person["telefones"]), 2)
        self.assertIn("dtatualizacao", person["telefones"][0])
        self.assertIn("dados_original", person["auxilios"][0])
        self.assertFalse(person["truncated"])
        self.assertEqual(self.search.status()["state"], "ready")

    def test_formatted_documents_phone_prefix_accents_abbreviations_and_combined_filters(self):
        self.build()
        cases = [{"documento": "000.000.000-01"}, {"telefone": "(61) 00000-0001"},
                 {"endereco": "quadra flor conjunto fict"}, {"endereco": "av aguas cla"},
                 {"q": "avenida águas", "documento": self.fixture.A},
                 {"endereco": "quadra flores", "telefone": "61000000002", "uf": "df"}]
        for filters in cases:
            with self.subTest(filters=filters):
                self.assertEqual([person["documento"] for person in self.search.search(filters)["people"]], [self.fixture.A])
        unnamed = self.search.search({"endereco": "rua fict"})["people"][0]
        self.assertEqual(unnamed["documento"], self.fixture.D)
        self.assertIsNone(unnamed["nome"])
        self.assertEqual(self.search.search({"q": "inexistente"})["people"], [])

    def test_keyset_pages_cursor_is_bound_to_filter_and_cannot_be_forged(self):
        self.build()
        filters = {"q": "ficticia"}
        first = self.search.search(filters, limit=1)
        self.assertTrue(first["has_more"])
        second = self.search.search(filters, limit=1, cursor=first["next_cursor"])
        self.assertNotEqual(first["people"][0]["id"], second["people"][0]["id"])
        with self.assertRaises(PortalCursorError):
            self.search.search({"uf": "DF"}, cursor=first["next_cursor"])
        with self.assertRaises(PortalCursorError):
            self.search.search(filters, cursor=first["next_cursor"] + "x")

    def test_resume_before_and_after_person_fts_does_not_duplicate(self):
        for stage in ("portal_source_committed", "portal_people_committed"):
            if self.index.exists():
                self.index.unlink()
            def stop(event):
                if event["stage"] == stage:
                    raise KeyboardInterrupt()
            with self.assertRaises(KeyboardInterrupt):
                self.build(progress=stop)
            self.assertEqual(self.search.status()["state"], "indexing")
            result = self.build()
            self.assertEqual(result["indexed_documents"], 4)
            self.assertEqual(result["indexed_records"], 9)
            with closing(sqlite3.connect(self.index)) as connection:
                self.assertEqual(connection.execute("SELECT count(*) FROM person_fts").fetchone()[0], 4)

    def test_changed_source_and_foreign_destination_refuse_without_overwriting(self):
        self.index.parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.index)) as connection:
            connection.execute("CREATE TABLE unrelated(x)")
        before = self.index.read_bytes()
        with self.assertRaises(PortalUnavailable):
            self.build()
        self.assertEqual(self.index.read_bytes(), before)
        self.index.unlink()
        self.build()
        with closing(sqlite3.connect(self.source)) as connection:
            connection.execute("UPDATE registros SET nome='ALTERADO' WHERE id=1")
            connection.commit()
        self.assertEqual(self.search.status()["state"], "stale")
        with self.assertRaises(PortalUnavailable):
            self.search.search({"uf": "DF"})

    def test_completed_index_accepts_copied_source_and_caches_its_validated_identity(self):
        self.build()
        copied_source = self.fixture.root / "copied.sqlite"
        shutil.copy2(self.source, copied_source)
        self.assertNotEqual(self.source.stat().st_ino, copied_source.stat().st_ino)
        self.assertEqual(self.source.stat().st_mtime_ns, copied_source.stat().st_mtime_ns)
        copied_search = PortalSearch(self.index, copied_source)
        with patch.object(portal_module, "_source", wraps=portal_module._source) as metadata_check:
            self.assertEqual(copied_search.status()["state"], "ready")
            self.assertEqual(copied_search.search({"documento": self.fixture.A})["people"][0]["documento"], self.fixture.A)
            self.assertEqual(copied_search.person(self.fixture.A)["counts"]["telefones"], 2)
            self.assertEqual(metadata_check.call_count, 1)
        before = self.index.read_bytes()
        events = []
        build_portal_index(copied_source, self.index, cache_mib=16, progress=events.append)
        self.assertTrue(events[-1]["already_complete"])
        self.assertEqual(self.index.read_bytes(), before)

    def test_copied_source_with_changed_request_is_refused_even_with_same_size_and_mtime(self):
        self.build()
        copied_source = self.fixture.root / "changed-copy.sqlite"
        shutil.copy2(self.source, copied_source)
        original = self.source.stat()
        with closing(sqlite3.connect(copied_source)) as connection:
            request = connection.execute("SELECT valor FROM _contatos_meta WHERE chave='request'").fetchone()[0]
            changed = request.replace("exact-nonblank-outer-v1", "exact-nonblank-outer-v2")
            self.assertNotEqual(request, changed)
            self.assertEqual(len(request), len(changed))
            connection.execute("UPDATE _contatos_meta SET valor=? WHERE chave='request'", (changed,))
            connection.commit()
        self.assertEqual(copied_source.stat().st_size, original.st_size)
        os.utime(copied_source, ns=(original.st_atime_ns, original.st_mtime_ns))
        copied_search = PortalSearch(self.index, copied_source)
        self.assertEqual(copied_search.status()["state"], "stale")
        with self.assertRaises(PortalUnavailable):
            copied_search.search({"documento": self.fixture.A})
        with self.assertRaises(PortalUnavailable):
            build_portal_index(copied_source, self.index, cache_mib=16)

    def test_partial_build_keeps_strict_file_identity_after_copy(self):
        def stop(event):
            if event["stage"] == "portal_source_committed":
                raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.build(progress=stop)
        copied_source = self.fixture.root / "copied-partial-source.sqlite"
        shutil.copy2(self.source, copied_source)
        with self.assertRaises(PortalUnavailable):
            build_portal_index(copied_source, self.index, cache_mib=16)
        self.assertFalse(self.index.exists())

    def test_export_is_bounded_and_empty_or_unsafe_filters_are_rejected(self):
        self.build()
        self.assertEqual(len(self.search.export_people({"uf": "DF"}, limit=1)), 1)
        for filters in ({}, {"q": "a"}, {"telefone": "61"}, {"nome": "x" * 257},
                        {"sql": "anything"}):
            with self.subTest(filters=filters), self.assertRaises(PortalError):
                self.search.search(filters)
        with self.assertRaises(PortalError):
            self.search.export_people({"uf": "DF"}, limit=10001)
        self.assertEqual(self.search.search({"q": '" OR 1=1 --'})["people"], [])

    def test_letter_number_boundaries_and_single_address_number_are_indexed_exactly(self):
        self.assertEqual(portal_module._tokens("QD12 CJ3", address=True), ["quadra", "12", "conjunto", "3"])
        self.assertEqual(validate_filters({"endereco": "qd12 cj3"}), {"endereco": "quadra 12 conjunto 3"})
        expression = portal_module._match(validate_filters({"endereco": "qd12 cj3"}))
        self.assertIn('endereco:"3"', expression)
        self.assertNotIn('endereco:"3"*', expression)
        self.build()
        for filters in ({"q": "000.000.000-01"}, {"q": "(61) 00000-0001"}):
            self.assertEqual(self.search.search(filters)["people"][0]["documento"], self.fixture.A)
        with self.assertRaises(PortalError):
            self.search.search({"q": "61"})

    def test_complete_cpf_does_not_also_match_longer_cnpj_with_same_prefix(self):
        fixture = fixture_module.UnifiedTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        cpf, cnpj = "00000000001", "00000000001001"
        fixture.build(aux_rows=[fixture.aux(cpf, "001")],
                      phones=[fixture.phone(cpf, "000000001"), fixture.phone(cnpj, "000000002")],
                      addresses=[])
        unify_databases(fixture.auxilio, fixture.contatos, fixture.output, cache_mib=16)
        index = fixture.root / "index.sqlite"
        build_portal_index(fixture.output, index, cache_mib=16, batch_size=2)
        search = PortalSearch(index, fixture.output)
        self.assertEqual([person["documento"] for person in search.search({"documento": cpf})["people"]], [cpf])
        self.assertEqual([person["documento"] for person in search.search({"documento": cnpj})["people"]], [cnpj])
        self.assertEqual({person["documento"] for person in search.search({"documento": "000"})["people"]}, {cpf, cnpj})
        self.assertNotIn('*', portal_module._match(validate_filters({"cep": "00000000"})))

    def test_result_memory_budget_is_cumulative_and_source_batches_are_bounded(self):
        with patch.object(portal_module, "MAX_BATCH_BYTES", 5000):
            self.build()
        with patch.object(portal_module, "MAX_RESULT_BYTES", 900):
            with self.assertRaisesRegex(PortalError, "memoria"):
                self.search.export_people({"uf": "DF"}, limit=100)

    def test_more_than_one_hundred_facts_keep_counts_and_mark_details_truncated(self):
        fixture = fixture_module.UnifiedTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.build(aux_rows=[fixture.aux(fixture.A, "001")],
                      phones=[fixture.phone(fixture.A, f"000000{number:03d}") for number in range(101)],
                      addresses=[fixture.address(fixture.A, "QD12 CJ3")])
        unify_databases(fixture.auxilio, fixture.contatos, fixture.output, cache_mib=16)
        index = fixture.root / "index.sqlite"
        build_portal_index(fixture.output, index, cache_mib=16, batch_size=50)
        search = PortalSearch(index, fixture.output)
        person = search.person(fixture.A)
        self.assertEqual(person["counts"]["telefones"], 101)
        self.assertEqual(len(person["telefones"]), 100)
        self.assertTrue(person["truncated"])
        self.assertEqual(search.search({"endereco": "quadra12 conjunto3"})["people"][0]["documento"], fixture.A)

    def test_native_search_and_person_facts_use_indexes_without_temporary_sort(self):
        self.build()
        with closing(sqlite3.connect(self.index)) as connection:
            plans = connection.execute("EXPLAIN QUERY PLAN SELECT rowid FROM person_fts WHERE person_fts MATCH ? "
                                       "AND rowid>? ORDER BY rowid LIMIT ?", ('uf:"df"', 0, 26)).fetchall()
            self.assertTrue(any("VIRTUAL TABLE INDEX" in row[3] for row in plans), plans)
            self.assertFalse(any("TEMP B-TREE" in row[3] for row in plans), plans)
            facts = connection.execute("EXPLAIN QUERY PLAN SELECT payload FROM facts WHERE person_id=? "
                                       "AND kind=? ORDER BY id LIMIT ?", (1, "enderecos", 3)).fetchall()
            self.assertTrue(any("idx_portal_facts_person" in row[3] for row in facts), facts)
            self.assertFalse(any("TEMP B-TREE" in row[3] for row in facts), facts)

    def test_cli_builds_and_reserved_source_paths_are_refused(self):
        for target in (self.source, Path(str(self.source) + "-journal"), Path(str(self.source) + "-wal")):
            with self.assertRaises(PortalError):
                build_portal_index(self.source, target, cache_mib=16)
        result = subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / "scripts" / "indexar_portal.py"),
                                 "--database", str(self.source), "--output", str(self.index), "--cache-mib", "16", "--batch-size", "2"],
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout.splitlines()[-1])["stage"], "complete")
        self.assertEqual(self.search.status()["state"], "ready")


if __name__ == "__main__":
    unittest.main()
