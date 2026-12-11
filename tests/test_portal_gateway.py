"""Public BFF and keyed native clients never share credentials or cookie jars."""
from http.cookies import SimpleCookie
import unittest

from fastapi.testclient import TestClient

from leitor_dados.portal_api import COOKIE
from leitor_dados.portal_gateway import WEB_COOKIE, create_portal_gateway
from tests import test_portal_api as people
from tests.test_portal_insomnia_collection import FakeIndexedAcervo


INTEGRATION = people.KEY + '_INTEGRATION'
BODY = {'filters': {'q': 'FICTITIOUS'}}


class PortalGatewayTests(unittest.TestCase):
    def setUp(self):
        self.people = people.FakeSearch()
        self.archive = FakeIndexedAcervo()
        self.app = create_portal_gateway(api_key=people.KEY, integration_key=INTEGRATION,
                                         store=self.people, acervo_store=self.archive)
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def login_web(self):
        response = self.client.post('/web/portal/session', json={'api_key': people.KEY})
        self.assertEqual(response.status_code, 200, response.text)
        return response

    def login_api(self, client=None):
        client = client or self.client
        response = client.post('/api/portal/session', json={}, headers={'X-API-Key': INTEGRATION})
        self.assertEqual(response.status_code, 200, response.text)
        return response

    def test_web_cookie_works_for_both_bff_searches_but_cannot_open_direct_apis(self):
        response = self.login_web()
        cookie = response.headers['set-cookie'].lower()
        self.assertIn('httponly', cookie)
        self.assertIn('samesite=strict', cookie)
        self.assertIn('path=/web/portal', cookie)
        self.assertNotIn(INTEGRATION, cookie)
        self.assertFalse(self.client.get('/web/portal/status').json()['auth_required'])
        self.assertEqual(self.client.post('/web/portal/search', json=BODY).status_code, 200)
        self.assertEqual(self.client.post('/web/portal/acervo/search', json={'q': 'FICTITIOUS'}).status_code, 200)
        for path in ('/api/portal/search', '/api/portal/acervo/search'):
            self.assertEqual(self.client.post(path, json=BODY).status_code, 401)
        self.assertEqual(self.client.get('/api/portal/status').status_code, 401)

    def test_api_key_is_required_on_every_native_call_and_does_not_log_into_web(self):
        self.assertEqual(self.client.post('/api/portal/session', json={'api_key': people.KEY}).status_code, 401)
        self.assertEqual(self.client.post('/api/portal/session', json={}, headers={'X-API-Key': people.KEY}).status_code, 401)
        self.assertEqual(self.client.post('/web/portal/session', json={'api_key': INTEGRATION}).status_code, 401)
        self.assertEqual(self.client.post('/api/portal/session?api_key='+INTEGRATION, json={}).status_code, 401)
        self.assertEqual(self.client.post('/api/portal/session', json={}, headers=[
            ('X-API-Key', INTEGRATION), ('X-API-Key', INTEGRATION)]).status_code, 401)
        self.assertEqual(self.client.post('/api/portal/session', json={}, headers={'X-API-Key':'x'*600}).status_code, 401)
        response = self.login_api()
        self.assertNotIn(WEB_COOKIE, response.headers['set-cookie'])
        self.assertNotIn(INTEGRATION, response.text)
        self.assertNotIn(people.KEY, response.text)
        self.assertEqual(self.client.post('/api/portal/search', json=BODY).status_code, 401)
        headers = {'X-API-Key': INTEGRATION}
        self.assertEqual(self.client.post('/api/portal/search', json=BODY, headers=headers).status_code, 200)
        self.assertEqual(self.client.post('/api/portal/acervo/search', json={'q':'FICTITIOUS'}, headers=headers).status_code, 200)
        self.assertEqual(self.client.post('/web/portal/search', json=BODY).status_code, 401)

    def test_renamed_or_tampered_native_cookie_cannot_forge_a_web_session(self):
        native = self.login_api()
        jar = SimpleCookie(native.headers['set-cookie'])
        token = jar[COOKIE].value
        self.client.cookies.clear()
        for value in (token, token + '.' + '0'*64, '☃'):
            # HTTP headers are Latin-1; unicode cookie syntax is tested as an escaped value.
            cookie = f'{WEB_COOKIE}={value}' if value != '☃' else f'{WEB_COOKIE}="\\u2603"'
            response = self.client.post('/web/portal/search', json=BODY, headers={'Cookie': cookie})
            self.assertEqual(response.status_code, 401)
        web = self.login_web()
        signed = SimpleCookie(web.headers['set-cookie'])[WEB_COOKIE].value
        self.client.cookies.clear()
        response = self.client.post('/web/portal/search', json=BODY,
                                    headers={'Cookie': f'{WEB_COOKIE}={signed[:-1]}x'})
        self.assertEqual(response.status_code, 401)

    def test_separate_clients_and_logouts_never_reuse_other_users_session(self):
        self.login_web()
        # A second HTTP cookie jar, not a second server lifespan.
        other = TestClient(self.app)
        self.addCleanup(other.close)
        self.assertEqual(other.post('/web/portal/search', json=BODY).status_code, 401)
        self.login_api(other)
        self.assertEqual(self.client.post('/web/portal/search', json=BODY).status_code, 200)
        self.assertEqual(other.delete('/api/portal/session', headers={'X-API-Key': INTEGRATION}).status_code, 200)
        self.assertEqual(other.post('/api/portal/search', json=BODY, headers={'X-API-Key': INTEGRATION}).status_code, 401)
        self.assertEqual(self.client.post('/web/portal/search', json=BODY).status_code, 200)
        self.assertEqual(self.client.delete('/web/portal/session').status_code, 200)
        self.assertIn('Max-Age=0', self.client.delete('/web/portal/session').headers['set-cookie'])
        self.assertEqual(self.client.post('/web/portal/search', json=BODY).status_code, 401)

    def test_origin_body_and_model_checks_stay_on_server_for_both_paths(self):
        self.login_web()
        self.login_api()
        for prefix in ('/web/portal', '/api/portal'):
            headers = {'X-API-Key': INTEGRATION}
            for attack in ({'Origin':'https://example.invalid'}, {'Sec-Fetch-Site':'cross-site'}):
                response = self.client.post(prefix+'/search', json=BODY, headers={**headers, **attack})
                self.assertEqual(response.status_code, 403)
            response = self.client.post(prefix+'/search', json=BODY,
                                        headers={**headers, 'Origin':'http://testserver'})
            self.assertEqual(response.status_code, 200, response.text)
            response = self.client.post(prefix+'/search', json={'filters':{'unknown':'PRIVATE_VALUE'}}, headers=headers)
            self.assertEqual(response.status_code, 422)
            self.assertNotIn('PRIVATE_VALUE', response.text)
            response = self.client.post(prefix+'/search', json={'filters':{'q':'x'*70000}}, headers=headers)
            self.assertEqual(response.status_code, 413)

    def test_cookie_secure_flag_is_kept_with_https_and_public_assets_have_no_keys(self):
        client = TestClient(self.app, base_url='https://testserver')
        self.addCleanup(client.close)
        response = client.post('/web/portal/session', json={'api_key': people.KEY})
        self.assertIn('Secure', response.headers['set-cookie'])
        self.assertIn('HttpOnly', response.headers['set-cookie'])
        for path in ('/', '/portal.js', '/acervo.js', '/portal.css', '/health/live'):
            response = client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn(people.KEY, response.text)
            self.assertNotIn(INTEGRATION, response.text)
            self.assertEqual(response.headers['cache-control'], 'no-store')
        self.assertEqual(client.get('/portal-api.key').status_code, 404)
        self.assertEqual(client.get('/config/portal-insomnia.example.json').status_code, 404)

    def test_exports_remain_valid_binary_responses_through_the_bff(self):
        self.login_web()
        for kind, signature in (('pdf', b'%PDF-'), ('xlsx', b'PK')):
            response = self.client.post('/web/portal/export', json={'format':kind, 'filters':{'q':'FICTITIOUS'}, 'limit':1})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.content.startswith(signature))
            self.assertIn('attachment', response.headers['content-disposition'])
            self.assertEqual(response.headers['x-export-people'], '1')
            self.assertEqual(int(response.headers['content-length']), len(response.content))

    def test_equal_or_missing_integration_secrets_are_rejected(self):
        for key in (people.KEY, '', None):
            with self.assertRaises(ValueError):
                create_portal_gateway(api_key=people.KEY, integration_key=key)


if __name__ == '__main__':
    unittest.main()
