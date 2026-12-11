"""Private source browsing shares portal authentication, not the person index."""
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from leitor_dados.portal_api import COOKIE, create_portal_app
from scripts.servir_portal import main
from tests.test_portal_api import KEY, FakeSearch


class FakeAcervo:
    def __init__(self):
        self.calls = []

    def status(self):
        self.calls.append(("status",))
        return {"state": "available", "total_sources": 2, "total_records": 42,
                "verification": "unconfirmed"}

    def sources(self, **options):
        self.calls.append(("sources", options))
        return {"sources": [{"id": 1, "path": "fictitious.csv", "format": "csv",
                             "state": "carregado", "rows": 42, "has_error": False}],
                "has_more": False, "next_after_id": None}

    def records(self, source_id, **options):
        self.calls.append(("records", source_id, options))
        return {"source": {"id": source_id, "path": "fictitious.csv", "format": "csv",
                           "state": "carregado", "rows": 42, "has_error": False},
                "records": [{"id": 3, "source_id": source_id, "ordinal": 1, "table": "",
                             "type": "registro", "data_preview": '{"example":"FICTITIOUS VALUE"}',
                             "text_truncated": False, "binary_bytes": 0}],
                "has_more": False, "next_after_id": None}


class AcervoPortalApiTests(unittest.TestCase):
    def setUp(self):
        self.store = FakeAcervo()
        self.client = TestClient(create_portal_app(api_key=KEY, acervo_store=self.store, search_enabled=False))
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def login(self):
        self.assertEqual(self.client.post("/api/portal/session", json={"api_key": KEY}).status_code, 200)

    def test_all_sources_records_and_counts_require_authentication_without_opening_the_store(self):
        result = self.client.get("/api/portal/status").json()
        self.assertEqual(result["state"], "disabled")
        self.assertEqual(result["acervo"], {"configured": True})
        self.assertNotIn("total_records", result)
        for method, path, body in (("GET", "status", None), ("POST", "sources", {}),
                                    ("POST", "records", {"source_id": 1})):
            response = self.client.request(method, "/api/portal/acervo/" + path, json=body)
            self.assertEqual(response.status_code, 401)
            self.assertNotIn("FICTITIOUS", response.text)
        self.assertEqual(self.store.calls, [])

    def test_authenticated_source_browsing_works_without_person_search_index(self):
        self.login()
        self.assertEqual(self.client.get("/api/portal/acervo/status").json()["total_records"], 42)
        response = self.client.post("/api/portal/acervo/sources", json={"q": "fictitious", "limit": 10})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["sources"][0]["id"], 1)
        response = self.client.post("/api/portal/acervo/records",
                                    json={"source_id": 1, "after_id": 2, "limit": 10})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.request.url.query, b"")
        self.assertEqual(self.store.calls[-1], ("records", 1, {"after_id": 2, "limit": 10}))
        self.assertEqual(response.json()["records"][0]["id"], 3)
        self.assertEqual(self.client.post("/api/portal/search", json={"filters": {"q": "example"}}).status_code, 503)
        self.assertEqual(self.client.get("/health/live").status_code, 200)

    def test_strict_bounds_unknown_fields_and_body_limits_reject_before_reading_sources(self):
        self.login()
        cases = [({"source_id": value}, "records") for value in (True, 1.5, "1", 0, -1, 2**53)]
        cases += [({"source_id": 1, "after_id": value}, "records") for value in (True, -1, 2**53)]
        cases += [({"source_id": 1, "limit": value}, "records") for value in (0, 51, True)]
        cases += [({"source_id": 1, "q": value}, "records") for value in (True, 12, [], None, "x" * 257)]
        cases += [({"q": "FICTITIOUS_PRIVATE_" * 30}, "sources"), ({"limit": 101}, "sources"),
                  ({"after_id": "1"}, "sources"), ({"database": "PRIVATE_PATH"}, "sources")]
        for body, path in cases:
            with self.subTest(body=body):
                response = self.client.post("/api/portal/acervo/" + path, json=body)
                self.assertEqual(response.status_code, 422)
                self.assertNotIn("PRIVATE", response.text)
        self.assertEqual(self.client.post("/api/portal/acervo/sources", json={"q": "x" * 70000}).status_code, 413)
        self.assertEqual(self.store.calls, [])

    def test_record_search_passes_source_and_literal_query_in_body_without_echoing_validation_errors(self):
        self.login()
        query = "FICTITIOUS ' OR 1=1 -- %_"
        response = self.client.post("/api/portal/acervo/records",
                                    json={"source_id": 2, "q": query, "after_id": 30, "limit": 5})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.request.url.query, b"")
        self.assertEqual(self.store.calls[-1], ("records", 2, {"q": query, "after_id": 30, "limit": 5}))

    def test_corrupt_unavailable_timeout_and_unknown_errors_never_echo_private_messages(self):
        self.login()
        from leitor_dados.acervo_browser import AcervoBrowserUnavailable, AcervoBrowserTimeout, AcervoSourceNotFound
        for error_type, status in ((AcervoBrowserUnavailable, 503), (AcervoBrowserTimeout, 503),
                                   (AcervoSourceNotFound, 404), (sqlite3.DatabaseError, 503),
                                   (ValueError, 400), (RuntimeError, 503)):
            error = error_type() if error_type is AcervoBrowserTimeout else error_type("PRIVATE CELL AND SQL AND PATH")
            with self.subTest(error_type=error_type), \
                    patch.object(self.store, "records", side_effect=error):
                response = self.client.post("/api/portal/acervo/records", json={"source_id": 1})
                self.assertEqual(response.status_code, status)
                self.assertNotIn("PRIVATE", response.text)

    def test_logout_and_cross_site_requests_cannot_retrieve_sources(self):
        self.login()
        for headers in ({"Origin": "https://example.invalid"}, {"Sec-Fetch-Site": "cross-site"}):
            self.assertEqual(self.client.post("/api/portal/acervo/records", json={"source_id": 1}, headers=headers).status_code, 403)
        cookie = self.client.cookies.get(COOKIE)
        self.assertEqual(self.client.delete("/api/portal/session").status_code, 200)
        self.client.cookies.set(COOKIE, cookie, domain="testserver.local", path="/api/portal")
        self.assertEqual(self.client.get("/api/portal/acervo/status").status_code, 401)
        self.assertEqual(self.store.calls, [])

    def test_people_search_remains_available_and_unconfigured_acervo_has_controlled_error(self):
        with TestClient(create_portal_app(api_key=KEY, store=FakeSearch())) as client:
            self.assertEqual(client.get("/api/portal/status").json()["acervo"], {"configured": False})
            client.post("/api/portal/session", json={"api_key": KEY})
            self.assertEqual(client.post("/api/portal/search", json={"filters": {"q": "ficticia"}}).status_code, 200)
            self.assertEqual(client.post("/api/portal/acervo/sources", json={}).status_code, 503)

    def test_cli_acervo_only_runs_loopback_without_creating_a_missing_database(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "missing.sqlite"
            key = Path(directory) / "key"
            with patch("uvicorn.run") as run:
                self.assertEqual(main(["--acervo-database", str(database), "--acervo-only", "--key-file", str(key)]), 0)
            app = run.call_args.args[0]
            self.assertEqual(run.call_args.kwargs["host"], "127.0.0.1")
            self.assertFalse(run.call_args.kwargs["access_log"])
            with TestClient(app) as client:
                self.assertEqual(client.post("/web/portal", json={"acao":"status"}).json()["state"], "disabled")
                client.post("/web/portal", json={"acao":"auth.entrar","dados":{"api_key":key.read_text().strip()}})
                self.assertEqual(client.post("/web/portal", json={"acao":"fontes.status"}).json()["state"], "missing")
            self.assertFalse(database.exists())


if __name__ == "__main__":
    unittest.main()
