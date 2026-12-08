from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import load_workbook
from pypdf import PdfReader

from leitor_dados.portal_api import COOKIE, create_portal_app
from scripts.servir_portal import prepare_key


KEY = "SYNTHETIC_PORTAL_TEST_KEY_000000000000000000"


class FakeSearch:
    def __init__(self):
        self.calls = []
        self.people = [{"documento": "00000000001", "nome": "PESSOA FICTÍCIA",
                        "telefones": [{"ddd": "61", "telefone": "000000001", "whatsapp": "0"}],
                        "enderecos": [{"cep": "00000000", "uf": "DF", "cidade": "CIDADE FICTÍCIA",
                                       "bairro": "BAIRRO FICTÍCIO", "endereco": "QUADRA FICTÍCIA 1"}],
                        "auxilios": [{"valor": "600,00", "municipio": "CIDADE FICTÍCIA", "uf": "DF"}],
                        "counts": {"telefones": 1, "enderecos": 1, "auxilios": 1}}]

    def status(self):
        return {"state": "ready", "indexed_documents": 1, "indexed_records": 3}

    def search(self, filters, limit=25, cursor=None):
        self.calls.append((filters, limit, cursor))
        return {"people": self.people, "next_cursor": None, "has_more": False, "limit": limit}

    def person(self, documento):
        return self.people[0] if documento == self.people[0]["documento"] else None

    def export_people(self, filters, limit=1000):
        self.calls.append((filters, limit, "export"))
        return self.people


class PortalApiTests(unittest.TestCase):
    def setUp(self):
        self.store = FakeSearch()
        self.client = TestClient(create_portal_app(api_key=KEY, store=self.store))
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def login(self):
        response = self.client.post("/api/portal/session", json={"api_key": KEY})
        self.assertEqual(response.status_code, 200)
        return response

    def test_all_personal_data_routes_require_login_and_status_hides_counts(self):
        status = self.client.get("/api/portal/status").json()
        self.assertTrue(status["auth_required"])
        self.assertNotIn("indexed_documents", status)
        for path, body in (("search", {"filters": {"q": "ficticia"}}),
                           ("person", {"documento": "00000000001"}),
                           ("export", {"format": "xlsx", "filters": {"q": "ficticia"}})):
            response = self.client.post("/api/portal/" + path, json=body)
            self.assertEqual(response.status_code, 401)
            self.assertNotIn("PESSOA", response.text)
        self.assertEqual(self.store.calls, [])

    def test_signed_in_search_and_details_preserve_text_and_never_use_query_strings(self):
        response = self.login()
        cookie = response.headers["set-cookie"].lower()
        self.assertIn("httponly", cookie)
        self.assertIn("samesite=strict", cookie)
        self.assertNotIn(KEY, cookie)
        response = self.client.post("/api/portal/search", json={"filters": {"documento": "00000000001"}, "limit": 10})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.request.url.query, b"")
        self.assertEqual(response.json()["people"][0]["documento"], "00000000001")
        self.assertEqual(self.store.calls[-1][0]["documento"], "00000000001")
        self.assertEqual(self.store.calls[-1][1], 10)
        self.assertFalse(self.client.get("/api/portal/status").json()["auth_required"])
        self.assertEqual(self.client.post("/api/portal/person", json={"documento": "00000000001"}).status_code, 200)
        self.assertEqual(self.client.post("/api/portal/person", json={"documento": "00000000002"}).status_code, 404)

    def test_logout_revokes_previously_issued_cookie(self):
        self.login()
        captured = self.client.cookies.get(COOKIE)
        self.assertEqual(self.client.delete("/api/portal/session").status_code, 200)
        self.client.cookies.set(COOKIE, captured, domain="testserver.local", path="/api/portal")
        self.assertEqual(self.client.post("/api/portal/search", json={"filters": {"q": "teste"}}).status_code, 401)

    def test_validation_body_limit_csrf_and_errors_do_not_echo_input(self):
        self.login()
        private = "PRIVATE_SYNTHETIC_INPUT_" * 20
        response = self.client.post("/api/portal/search", json={"filters": {"nome": private}})
        self.assertEqual(response.status_code, 422)
        self.assertNotIn(private, response.text)
        response = self.client.post("/api/portal/search", json={"filters": {"q": "x" * 70000}})
        self.assertEqual(response.status_code, 413)
        response = self.client.post("/api/portal/session", json={"api_key": KEY}, headers={"Origin": "https://example.invalid"})
        self.assertEqual(response.status_code, 403)
        response = self.client.post("/api/portal/search", json={"filters": {"q": "teste"}}, headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(response.status_code, 403)
        with patch.object(self.store, "search", side_effect=RuntimeError(private)):
            response = self.client.post("/api/portal/search", json={"filters": {"q": "teste"}})
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(private, response.text)

    def test_real_downloads_are_valid_formatted_xlsx_and_pdf(self):
        self.login()
        for extension in ("xlsx", "pdf"):
            response = self.client.post("/api/portal/export", json={"format": extension, "filters": {"q": "ficticia"}, "limit": 10})
            self.assertEqual(response.status_code, 200, response.text[:300] if response.status_code != 200 else "")
            self.assertEqual(response.headers["x-export-people"], "1")
            self.assertIn("attachment", response.headers["content-disposition"])
            self.assertEqual(response.headers["cache-control"], "no-store")
            if extension == "xlsx":
                workbook = load_workbook(BytesIO(response.content), read_only=True)
                self.addCleanup(workbook.close)
                self.assertIn("Pessoas", workbook.sheetnames)
                cells = [cell for row in workbook["Pessoas"] for cell in row if cell.value == "00000000001"]
                self.assertTrue(cells)
                self.assertTrue(all(cell.data_type == "s" for cell in cells))
            else:
                reader = PdfReader(BytesIO(response.content))
                self.assertGreaterEqual(len(reader.pages), 1)
                self.assertIn("00000000001", "".join(page.extract_text() for page in reader.pages))
        self.assertEqual(self.client.post("/api/portal/export", json={"format": "pdf", "limit": 501}).status_code, 400)

    def test_login_limits_failed_attempts_and_https_cookie_is_secure(self):
        for _ in range(10):
            response = self.client.post("/api/portal/session", json={"api_key": "synthetic-invalid"})
            self.assertEqual(response.status_code, 401)
        self.assertEqual(self.client.post("/api/portal/session", json={"api_key": KEY}).status_code, 429)
        with TestClient(create_portal_app(api_key=KEY, store=self.store), base_url="https://testserver") as client:
            response = client.post("/api/portal/session", json={"api_key": KEY})
            self.assertIn("secure", response.headers["set-cookie"].lower())

    def test_static_interface_has_no_external_assets_and_sets_privacy_headers(self):
        for path, media_type in (("/", "text/html"), ("/portal.js", "text/javascript"), ("/portal.css", "text/css")):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertIn(media_type, response.headers["content-type"])
            self.assertIn("frame-ancestors 'none'", response.headers["content-security-policy"])
            self.assertEqual(response.headers["referrer-policy"], "no-referrer")
        html = self.client.get("/").text
        self.assertNotIn("https://", html)
        self.assertNotIn("00000000001", html)

    def test_generated_key_is_stable_private_and_never_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config" / "portal.key"
            first = prepare_key(path)
            self.assertGreaterEqual(len(first), 24)
            self.assertEqual(prepare_key(path), first)
            self.assertEqual(path.read_text().strip(), first)
            path.write_text("invalid", encoding="utf-8")
            with self.assertRaises(ValueError):
                prepare_key(path)
            self.assertEqual(path.read_text(), "invalid")


if __name__ == "__main__":
    unittest.main()
