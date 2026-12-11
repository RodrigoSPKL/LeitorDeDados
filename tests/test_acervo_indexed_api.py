"""The portal uses prepared candidates instead of silently scanning the archive."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from leitor_dados.acervo_browser import AcervoBrowser
from leitor_dados.acervo_index_build import build_acervo_index
from leitor_dados.portal_api import create_portal_app
from scripts.indexar_acervo import main as build_main
from scripts.servir_portal import main as serve_main
from tests import test_acervo_browser as fixtures
from tests.test_portal_api import KEY


class AcervoIndexedApiTests(unittest.TestCase):
    setUp = fixtures.AcervoBrowserTests.setUp
    query = fixtures.AcervoBrowserTests.query
    fingerprint = fixtures.AcervoBrowserTests.fingerprint

    def index_path(self):
        return self.database.with_name(self.database.stem + "_Pesquisa.sqlite")

    def build(self, **options):
        return build_acervo_index(self.database, self.index_path(), cache_mib=16,
                                  batch_size=2, batch_mib=1, **options)

    def client(self):
        return TestClient(create_portal_app(api_key=KEY, acervo_database=self.database,
                                           search_enabled=False))

    def login(self, client):
        self.assertEqual(client.post("/api/portal/session", json={"api_key": KEY}).status_code, 200)

    def test_default_index_missing_never_starts_the_original_global_scan(self):
        with self.client() as client:
            self.login(client)
            with patch.object(AcervoBrowser, "_scan", side_effect=AssertionError("RAW SCAN MUST NOT RUN")):
                status = client.get("/api/portal/acervo/status").json()
                self.assertEqual(status["total_records"], 6)
                self.assertEqual(status["search_index"], {"state": "missing"})
                response = client.post("/api/portal/acervo/search", json={"q": "FICTITIOUS"})
                self.assertEqual(response.status_code, 503)
                self.assertIn("indexar_acervo.py", response.json()["detail"])
            self.assertEqual(client.post("/api/portal/acervo/records", json={"source_id": 1}).status_code, 200)
        self.assertFalse(self.index_path().exists())

    def test_ready_index_returns_source_rows_without_calling_the_raw_scan(self):
        before = self.fingerprint()
        self.build()
        with self.client() as client:
            self.assertEqual(client.post("/api/portal/acervo/search", json={"q": "FICTITIOUS"}).status_code, 401)
            self.login(client)
            with patch.object(AcervoBrowser, "_scan", side_effect=AssertionError("RAW SCAN MUST NOT RUN")):
                status = client.get("/api/portal/acervo/status").json()
                self.assertEqual(status["search_index"]["state"], "ready")
                response = client.post("/api/portal/acervo/search", json={"q": "FiCtItIoUs"})
            self.assertEqual(response.status_code, 200)
            result = response.json()
            self.assertEqual(result["mode"], "indexed")
            self.assertEqual([r["id"] for r in result["records"]], [1, 2, 3])
            self.assertEqual(result["candidate_rows"], 3)
            self.assertNotIn("source_path", result["index"])
            self.assertFalse(result["has_more"])
        self.assertEqual(self.fingerprint(), before)

    def test_partial_index_can_be_queried_and_grow_without_restarting_the_portal(self):
        def interrupt_after_commit(event):
            if event["stage"] == "index_rows_committed":
                raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.build(progress=interrupt_after_commit)
        with self.client() as client:
            self.login(client)
            partial = client.post("/api/portal/acervo/search", json={"q": "FICTITIOUS"}).json()
            self.assertEqual(partial["index"]["state"], "building")
            self.assertEqual(partial["index"]["last_id"], 2)
            self.assertEqual([r["id"] for r in partial["records"]], [1, 2])
            self.build()
            self.assertEqual(client.get("/api/portal/acervo/status").json()["search_index"]["state"], "ready")
            finished = client.post("/api/portal/acervo/search", json={"q": "FICTITIOUS"}).json()
            self.assertEqual([r["id"] for r in finished["records"]], [1, 2, 3])

    def test_short_indexed_query_is_explained_and_stale_index_does_not_fall_back(self):
        self.build()
        with self.client() as client:
            self.login(client)
            response = client.post("/api/portal/acervo/search", json={"q": "ab"})
            self.assertEqual(response.status_code, 400)
            self.assertIn("três", response.json()["detail"])
        self.query("UPDATE registros SET dados='FICTITIOUS CHANGED' WHERE id=6")
        with self.client() as client:
            self.login(client)
            with patch.object(AcervoBrowser, "_scan", side_effect=AssertionError("RAW SCAN MUST NOT RUN")):
                self.assertEqual(client.get("/api/portal/acervo/status").json()["search_index"]["state"], "stale")
                self.assertEqual(client.post("/api/portal/acervo/search", json={"q": "FICTITIOUS"}).status_code, 503)

    def test_explicit_legacy_scan_is_opt_in_and_still_preserves_original(self):
        before = self.fingerprint()
        with patch.dict(os.environ, {"PORTAL_ACERVO_INDEX": "EXPLICIT_SCAN_IGNORES_ENV.sqlite"}), \
                TestClient(create_portal_app(api_key=KEY, acervo_database=self.database,
                                             acervo_scan=True, search_enabled=False)) as client:
            self.login(client)
            self.assertNotIn("search_index", client.get("/api/portal/acervo/status").json())
            result = client.post("/api/portal/acervo/search", json={"q": "FICTITIOUS"}).json()
            self.assertNotIn("mode", result)
            self.assertEqual(result["scanned_rows"], 6)
        self.assertEqual(self.fingerprint(), before)

    def test_cli_uses_derived_index_path_and_preserves_default_loopback(self):
        self.build()
        with tempfile.TemporaryDirectory() as folder, patch("uvicorn.run") as run, redirect_stdout(StringIO()):
            self.assertEqual(serve_main(["--acervo-database", str(self.database), "--acervo-only",
                                        "--key-file", str(Path(folder) / "key")]), 0)
            self.assertEqual(run.call_args.kwargs["host"], "127.0.0.1")
            with TestClient(run.call_args.args[0]) as client:
                key = (Path(folder) / "key").read_text().strip()
                client.post("/web/portal", json={"acao":"auth.entrar","dados":{"api_key":key}})
                self.assertEqual(client.post("/web/portal", json={"acao":"fontes.status"}).json()["search_index"]["state"], "ready")
                web = client.post("/web/portal", json={"acao":"fontes.buscar","dados":{"q":"FICTITIOUS"}})
                self.assertEqual(web.status_code, 200)
                self.assertEqual(web.json()["mode"], "indexed")
                integration_key = (Path(folder) / "key-api").read_text().strip()
                self.assertNotEqual(integration_key, key)
                headers = {"X-API-Key": integration_key}
                self.assertEqual(client.post("/api/portal", json={"acao":"auth.entrar","dados":{}}, headers=headers).status_code, 200)
                native = client.post("/api/portal", json={"acao":"fontes.buscar","dados":{"q":"FICTITIOUS"}}, headers=headers)
                self.assertEqual(native.status_code, 200)
                self.assertEqual(native.json()["records"], web.json()["records"])

    def test_build_cli_prepares_and_reuses_index_without_exposing_source_rows(self):
        before = self.fingerprint()
        output = StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            args = ["--database", str(self.database), "--cache-mib", "16", "--batch-size", "2"]
            self.assertEqual(build_main(args), 0)
            self.assertEqual(build_main(args), 0)
        self.assertIn("index_already_complete", output.getvalue())
        self.assertNotIn("PRIVATE ERROR", output.getvalue())
        self.assertNotIn("FICTITIOUS <script>", output.getvalue())
        self.assertEqual(self.fingerprint(), before)


if __name__ == "__main__":
    unittest.main()
