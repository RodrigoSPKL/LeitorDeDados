"""Global archive searches use the private, bounded read-only API."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from leitor_dados.acervo_import import _open_database
from leitor_dados.portal_api import create_portal_app
from tests.test_acervo_portal_api import FakeAcervo
from tests.test_portal_api import KEY


class FakeGlobalAcervo(FakeAcervo):
    def global_search(self, **options):
        self.calls.append(("global_search", options))
        return {"records": [], "query": options["q"], "scanned_rows": 20,
                "skipped_rows": 2, "skipped_ranges": [], "has_more": True,
                "next_after_id": 30, "last_examined": 30, "cursor_position": 30,
                "upper_id": 200, "total_records": 200, "scan_limited": True}


class AcervoGlobalApiTests(unittest.TestCase):
    def setUp(self):
        self.store = FakeGlobalAcervo()
        self.client = TestClient(create_portal_app(api_key=KEY, acervo_store=self.store,
                                                 search_enabled=False))
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def login(self):
        self.assertEqual(self.client.post("/api/portal/session", json={"api_key": KEY}).status_code, 200)

    def test_global_search_requires_login_and_honors_logout(self):
        path = "/api/portal/acervo/search"
        self.assertEqual(self.client.post(path, json={"q": "FICTITIOUS"}).status_code, 401)
        self.login()
        self.client.delete("/api/portal/session")
        self.assertEqual(self.client.post(path, json={"q": "FICTITIOUS"}).status_code, 401)
        self.assertEqual(self.store.calls, [])

    def test_literal_query_and_cursor_are_sent_only_in_the_request_body(self):
        self.login()
        query = "FICTITIOUS ' OR 1=1 -- %_"
        response = self.client.post("/api/portal/acervo/search",
                                    json={"q": query, "after_id": 10, "limit": 7})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.request.url.query, b"")
        self.assertEqual(self.store.calls, [("global_search", {"q": query, "after_id": 10, "limit": 7})])
        self.assertEqual(response.json()["next_after_id"], 30)
        self.assertEqual(response.json()["skipped_rows"], 2)
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_invalid_blank_nul_and_unbounded_queries_never_reach_the_store(self):
        self.login()
        bodies = [{}]
        bodies += [{"q": value} for value in ("", " \t\n", "PRIVATE\x00VALUE", "x" * 257,
                                              True, 12, [], None)]
        bodies += [{"q": "FICTITIOUS", "after_id": value} for value in (True, -1, "1", 2**53)]
        bodies += [{"q": "FICTITIOUS", "limit": value} for value in (0, 51, True, 1.5)]
        bodies += [{"q": "FICTITIOUS", "source_id": 1},
                   {"q": "FICTITIOUS", "database": "PRIVATE_PATH"}]
        for body in bodies:
            with self.subTest(body=body):
                response = self.client.post("/api/portal/acervo/search", json=body)
                self.assertEqual(response.status_code, 422)
                self.assertNotIn("PRIVATE", response.text)
        self.assertEqual(self.client.post("/api/portal/acervo/search", json={"q": "x" * 70000}).status_code, 413)
        self.assertEqual(self.store.calls, [])

    def test_cross_site_global_queries_are_rejected_before_reading(self):
        self.login()
        for headers in ({"Origin": "https://example.invalid"}, {"Sec-Fetch-Site": "cross-site"}):
            response = self.client.post("/api/portal/acervo/search", json={"q": "FICTITIOUS"}, headers=headers)
            self.assertEqual(response.status_code, 403)
        self.assertEqual(self.store.calls, [])

    def test_failures_never_echo_records_sql_or_server_paths(self):
        self.login()
        from leitor_dados.acervo_browser import AcervoBrowserUnavailable, AcervoBrowserTimeout
        for error, status in ((AcervoBrowserUnavailable("PRIVATE PATH"), 503),
                              (AcervoBrowserTimeout(), 503),
                              (sqlite3.DatabaseError("PRIVATE SQL"), 503),
                              (ValueError("PRIVATE QUERY"), 400),
                              (RuntimeError("PRIVATE RECORD"), 503)):
            with self.subTest(error=type(error).__name__), \
                    patch.object(self.store, "global_search", side_effect=error):
                response = self.client.post("/api/portal/acervo/search", json={"q": "FICTITIOUS"})
                self.assertEqual(response.status_code, status)
                self.assertNotIn("PRIVATE", response.text)

    def test_unconfigured_archive_does_not_fall_back_to_people_search(self):
        with TestClient(create_portal_app(api_key=KEY, search_enabled=False)) as client:
            client.post("/api/portal/session", json={"api_key": KEY})
            self.assertEqual(client.post("/api/portal/acervo/search", json={"q": "FICTITIOUS"}).status_code, 503)

    def test_real_database_exclusions_apply_to_global_source_search_and_browsing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            database = root / "fictitious.sqlite"
            with closing(_open_database(database, root, cache_mib=16, encoding="auto")) as connection:
                connection.executemany("INSERT INTO fontes(id,caminho,assinatura,formato,estado,linhas) VALUES(?,?,?,?,?,?)", [
                    (1, "fiction-A.txt", "[]", "text", "carregado", 2),
                    (2, "fiction-B.txt", "[]", "text", "carregado", 3),
                ])
                texts = ("", "FICTITIOUS A", "  Legal Entity Data - Basic  ", " \u2014\u00b7\u2014 ", "FICTITIOUS B")
                connection.executemany("INSERT INTO registros VALUES(?,?,?,?,?,?,?)", [
                    (i, 1 if i <= 2 else 2, i if i <= 2 else i - 2, "", "texto",
                     json.dumps({"texto": value}), None)
                    for i, value in enumerate(texts, 1)
                ])
                connection.executemany("INSERT INTO lotes(fonte_id,primeiro_id,ultimo_id,linhas,checkpoint) VALUES(?,?,?,?,?)", [
                    (1, 1, 2, 2, "{}"), (2, 3, 5, 3, "{}"),
                ])
            before = hashlib.sha256(database.read_bytes()).digest()
            with TestClient(create_portal_app(api_key=KEY, acervo_database=database,
                                              search_enabled=False, acervo_scan=True)) as client:
                client.post("/api/portal/session", json={"api_key": KEY})
                global_result = client.post("/api/portal/acervo/search", json={"q": "texto"})
                self.assertEqual(global_result.status_code, 200)
                result = global_result.json()
                self.assertEqual([row["id"] for row in result["records"]], [2, 5])
                self.assertEqual([row["source"]["id"] for row in result["records"]], [1, 2])
                self.assertEqual(result["skipped_rows"], 3)
                self.assertFalse(result["has_more"])
                for source_id, query, expected in ((1, "", [2]), (2, "texto", [5])):
                    response = client.post("/api/portal/acervo/records", json={"source_id": source_id, "q": query})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual([row["id"] for row in response.json()["records"]], expected)
            self.assertEqual(hashlib.sha256(database.read_bytes()).digest(), before)
            self.assertFalse(any(Path(str(database) + suffix).exists() for suffix in ("-journal", "-wal", "-shm")))


if __name__ == "__main__":
    unittest.main()
