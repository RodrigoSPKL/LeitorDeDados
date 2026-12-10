"""Physical cleanup, portal visibility and verification work together."""
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import threading
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from leitor_dados.acervo_clean import clean_acervo
from leitor_dados.acervo_import import AcervoImportError, _open_database
from leitor_dados.acervo_index_build import build_acervo_index
from leitor_dados.acervo_search_index import create_index_schema
from leitor_dados.acervo_diagnostics import _identity
from leitor_dados.portal_api import create_portal_app
from scripts import limpar_acervo
from tests import test_acervo_browser as fixtures
from tests.test_portal_api import KEY


class AcervoCleanupIntegrationTests(unittest.TestCase):
    setUp = fixtures.AcervoBrowserTests.setUp
    query = fixtures.AcervoBrowserTests.query
    fingerprint = fixtures.AcervoBrowserTests.fingerprint

    def disposable_source(self):
        self.query("INSERT INTO fontes(id,caminho,assinatura,formato,estado,linhas) VALUES(4,'fictitious-attachment.jpg','[1,1,3751,0]','binary','carregado',1)")
        self.query("INSERT INTO registros VALUES(7,4,1,'','arquivo_bloco',?,?)",
                   ('{"bloco":1,"bytes":3751}', b"F" * 3751))
        self.query("INSERT INTO lotes(fonte_id,primeiro_id,ultimo_id,linhas,checkpoint) VALUES(4,7,7,1,'{}')")

    def test_cleanup_cli_physically_removes_singleton_and_uses_a_new_searchable_database(self):
        self.disposable_source()
        before = self.fingerprint()
        output = self.database.with_name("fictitious_Limpa.sqlite")
        stream = StringIO()
        with redirect_stdout(stream), redirect_stderr(stream):
            self.assertEqual(limpar_acervo.main(["--database", str(self.database), "--cache-mib", "16",
                                               "--batch-size", "2", "--sem-prefetch"]), 0)
        self.assertIn("clean_database_ready", stream.getvalue())
        with closing(sqlite3.connect(output)) as connection:
            self.assertEqual(connection.execute("SELECT id_original FROM registros ORDER BY id").fetchall(), [(i,) for i in range(1, 7)])
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM fontes WHERE id=4").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT conteudo FROM registros WHERE id=6").fetchone()[0], b"Z" * 100000)
        index = output.with_name(output.stem + "_Pesquisa.sqlite")
        build_acervo_index(output, index, cache_mib=16)
        with TestClient(create_portal_app(api_key=KEY, acervo_database=output, search_enabled=False)) as client:
            client.post("/api/portal/session", json={"api_key": KEY})
            overview = client.get("/api/portal/acervo/status").json()
            self.assertEqual(overview["cleanup"]["single_binary_rows"], 1)
            self.assertEqual(overview["cleanup"]["removed_sources"], 1)
            self.assertEqual(overview["total_records"], 6)
            self.assertEqual(overview["search_index"]["state"], "ready")
            self.assertEqual([row["id"] for row in client.post("/api/portal/acervo/search", json={"q": "FICTITIOUS"}).json()["records"]], [1, 2, 3])
        clean_before = output.read_bytes()
        with self.assertRaises(AcervoImportError):
            _open_database(output, output.parent, cache_mib=16, encoding="auto")
        self.assertEqual(output.read_bytes(), clean_before)
        self.assertEqual(self.fingerprint(), before)

    def test_old_binary_postings_and_source_browsing_apply_new_filter_without_rebuilding(self):
        self.disposable_source()
        index = self.root / "old-postings.sqlite"
        with closing(sqlite3.connect(index)) as connection:
            create_index_schema(connection, {"source_path": str(self.database),
                "source_identity": json.dumps(list(_identity(self.database))), "upper_id": 7,
                "last_id": 7, "scanned_rows": 7, "indexed_rows": 1, "hidden_rows": 0,
                "gap_rows": 0, "gap_count": 0, "state": "ready"})
            connection.execute("INSERT INTO fts_text(rowid,body) VALUES(7,?)", ('{"bloco":1,"bytes":3751}',))
            connection.commit()
        with TestClient(create_portal_app(api_key=KEY, acervo_database=self.database,
                                          acervo_index=index, search_enabled=False)) as client:
            client.post("/api/portal/session", json={"api_key": KEY})
            page = client.post("/api/portal/acervo/records", json={"source_id": 4}).json()
            self.assertEqual(page["records"], [])
            self.assertEqual(page["skipped_rows"], 1)
            result = client.post("/api/portal/acervo/search", json={"q": "bloco"}).json()
            self.assertEqual(result["mode"], "indexed")
            self.assertEqual(result["records"], [])
            self.assertEqual(result["skipped_rows"], 1)

    def test_unreadable_original_ranges_remain_explicit_after_clean_index_is_ready(self):
        self.disposable_source()
        self.query("DELETE FROM registros WHERE id=2")
        before = self.fingerprint()
        output = self.root / "partial_Limpa.sqlite"
        result = clean_acervo(self.database, output, cache_mib=16, batch_size=2)
        self.assertEqual((result["state"], result["unreadable_rows"], result["removed_rows"]), ("partial", 1, 1))
        build_acervo_index(output, output.with_name(output.stem + "_Pesquisa.sqlite"), cache_mib=16)
        with TestClient(create_portal_app(api_key=KEY, acervo_database=output, search_enabled=False)) as client:
            self.assertNotIn("cleanup", client.get("/api/portal/status").json())
            client.post("/api/portal/session", json={"api_key": KEY})
            status = client.get("/api/portal/acervo/status").json()
            self.assertEqual(status["verification"], "unconfirmed")
            self.assertEqual(status["cleanup"]["unreadable_rows"], 1)
            self.assertEqual(status["search_index"]["state"], "ready")
        self.assertEqual(self.fingerprint(), before)

    def test_read_ahead_starts_only_for_verification_and_cancels_on_completion(self):
        warmed = threading.Event()
        def helper(pid, path, **options):
            self.assertEqual(pid, os.getpid())
            self.assertEqual(path, self.database)
            warmed.set()
            options["stop_event"].wait(1)
            return {"reason": "cancelled"}
        with redirect_stdout(StringIO()), patch.object(limpar_acervo.prefetch_sqlite, "_supported_platform", return_value=True), \
                patch.object(limpar_acervo.prefetch_sqlite, "prefetch", side_effect=helper) as run:
            context = limpar_acervo._CleanupProgress(self.database)
            with context as progress:
                progress({"stage": "clean_rows_committed"})
                run.assert_not_called()
                progress({"stage": "verifying_clean_database"})
                self.assertTrue(warmed.wait(1))
                progress({"stage": "clean_complete"})
            self.assertTrue(context.stop.is_set())
            self.assertFalse(context.worker.is_alive())

    def test_optional_read_ahead_failure_does_not_skip_mandatory_verification(self):
        from leitor_dados import acervo_clean
        output = self.root / "prefetch_Limpa.sqlite"
        stream = StringIO()
        with redirect_stdout(stream), redirect_stderr(stream), \
                patch.object(limpar_acervo.prefetch_sqlite, "_supported_platform", return_value=True), \
                patch.object(limpar_acervo.prefetch_sqlite, "prefetch", side_effect=ValueError("PRIVATE PREFETCH MESSAGE")), \
                patch.object(acervo_clean, "_verify", wraps=acervo_clean._verify) as verify:
            self.assertEqual(limpar_acervo.main(["--database", str(self.database), "--output", str(output), "--cache-mib", "16"]), 0)
        self.assertEqual(verify.call_count, 1)
        self.assertNotIn("PRIVATE", stream.getvalue())


if __name__ == "__main__":
    unittest.main()
