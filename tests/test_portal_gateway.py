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

    def web(self, acao, dados=None, *, client=None, **options):
        return (client or self.client).post('/web/portal', json={'acao':acao, 'dados':dados or {}}, **options)

    def native(self, acao, dados=None, *, client=None, key=INTEGRATION, headers=None):
        if headers is None:
            headers = {'X-API-Key':key} if key is not None else {}
        return (client or self.client).post('/api/portal', json={'acao':acao, 'dados':dados or {}}, headers=headers)

    def login_web(self):
        response = self.web('auth.entrar', {'api_key':people.KEY})
        self.assertEqual(response.status_code, 200, response.text)
        return response

    def login_api(self, client=None):
        response = self.native('auth.entrar', client=client)
        self.assertEqual(response.status_code, 200, response.text)
        return response

    def test_web_cookie_works_for_both_bff_searches_but_cannot_open_direct_apis(self):
        response = self.login_web()
        cookie = response.headers['set-cookie'].lower()
        self.assertIn('httponly', cookie)
        self.assertIn('samesite=strict', cookie)
        self.assertIn('path=/web/portal', cookie)
        self.assertNotIn(INTEGRATION, cookie)
        self.assertFalse(self.web('status').json()['auth_required'])
        self.assertEqual(self.web('pessoas.buscar', BODY).status_code, 200)
        self.assertEqual(self.web('fontes.buscar', {'q':'FICTITIOUS'}).status_code, 200)
        for acao in ('pessoas.buscar', 'fontes.buscar', 'status'):
            self.assertEqual(self.native(acao, key=None).status_code, 401)

    def test_api_key_is_required_on_every_native_call_and_does_not_log_into_web(self):
        self.assertEqual(self.native('auth.entrar', {'api_key':people.KEY}, key=None).status_code, 401)
        self.assertEqual(self.native('auth.entrar', key=people.KEY).status_code, 401)
        self.assertEqual(self.web('auth.entrar', {'api_key':INTEGRATION}).status_code, 401)
        self.assertEqual(self.client.post('/api/portal?api_key='+INTEGRATION,
                         json={'acao':'auth.entrar'}).status_code, 401)
        self.assertEqual(self.native('auth.entrar', headers=[('X-API-Key',INTEGRATION),
                         ('X-API-Key',INTEGRATION)]).status_code, 401)
        self.assertEqual(self.native('auth.entrar', key='x'*600).status_code, 401)
        response = self.login_api()
        self.assertNotIn(WEB_COOKIE, response.headers['set-cookie'])
        self.assertNotIn(INTEGRATION, response.text)
        self.assertNotIn(people.KEY, response.text)
        self.assertEqual(self.native('pessoas.buscar', BODY, key=None).status_code, 401)
        self.assertEqual(self.native('pessoas.buscar', BODY).status_code, 200)
        self.assertEqual(self.native('fontes.buscar', {'q':'FICTITIOUS'}).status_code, 200)
        self.assertEqual(self.web('pessoas.buscar', BODY).status_code, 401)

    def test_renamed_or_tampered_native_cookie_cannot_forge_a_web_session(self):
        native = self.login_api()
        token = SimpleCookie(native.headers['set-cookie'])[COOKIE].value
        self.client.cookies.clear()
        for value in (token, token+'.'+'0'*64):
            response = self.web('pessoas.buscar', BODY, headers={'Cookie':f'{WEB_COOKIE}={value}'})
            self.assertEqual(response.status_code, 401)
        web = self.login_web()
        signed = SimpleCookie(web.headers['set-cookie'])[WEB_COOKIE].value
        self.client.cookies.clear()
        self.assertEqual(self.web('pessoas.buscar', BODY,
            headers={'Cookie':f'{WEB_COOKIE}={signed[:-1]}x'}).status_code, 401)

    def test_separate_clients_and_logouts_never_reuse_other_users_session(self):
        self.login_web()
        other = TestClient(self.app)
        self.addCleanup(other.close)
        self.assertEqual(self.web('pessoas.buscar', BODY, client=other).status_code, 401)
        self.login_api(other)
        self.assertEqual(self.web('pessoas.buscar', BODY).status_code, 200)
        self.assertEqual(self.native('auth.sair', client=other).status_code, 200)
        self.assertEqual(self.native('pessoas.buscar', BODY, client=other).status_code, 401)
        self.assertEqual(self.web('pessoas.buscar', BODY).status_code, 200)
        self.assertEqual(self.web('auth.sair').status_code, 200)
        self.assertIn('Max-Age=0', self.web('auth.sair').headers['set-cookie'])
        self.assertEqual(self.web('pessoas.buscar', BODY).status_code, 401)

    def test_origin_body_and_model_checks_stay_on_server_for_both_paths(self):
        self.login_web()
        self.login_api()
        for path in ('/web/portal', '/api/portal'):
            headers = {'X-API-Key':INTEGRATION}
            body = {'acao':'pessoas.buscar', 'dados':BODY}
            for attack in ({'Origin':'https://example.invalid'}, {'Sec-Fetch-Site':'cross-site'}):
                self.assertEqual(self.client.post(path,json=body,headers={**headers,**attack}).status_code,403)
            response = self.client.post(path,json=body,headers={**headers,'Origin':'http://testserver'})
            self.assertEqual(response.status_code,200,response.text)
            response = self.client.post(path,json={'acao':'pessoas.buscar','dados':{'filters':{'unknown':'PRIVATE_VALUE'}}},headers=headers)
            self.assertEqual(response.status_code,422)
            self.assertNotIn('PRIVATE_VALUE',response.text)
            self.assertEqual(self.client.post(path,json={'acao':'pessoas.buscar','dados':{'filters':{'q':'x'*70000}}},headers=headers).status_code,413)

    def test_common_entry_refuses_unknown_operations_duplicate_fields_and_routing_input(self):
        self.login_web()
        before = list(self.people.calls), list(self.archive.calls)
        for body in ({}, {'acao':'PRIVATE_UNKNOWN'}, {'acao':'status','dados':[]},
                     {'acao':'status','dados':{},'path':'PRIVATE_PATH'},
                     {'acao':'status','dados':{'url':'PRIVATE_URL'}},
                     {'acao':'pessoas.buscar','dados':{'limit':True}},
                     {'acao':'fontes.registros','dados':{'source_id':'1'}}):
            response = self.client.post('/web/portal',json=body)
            self.assertEqual(response.status_code,422,response.text)
            self.assertNotIn('PRIVATE',response.text)
        for raw in ('{', '{"acao":"status","acao":"pessoas.buscar"}',
                    '{"acao":"status","dados":{"x":NaN}}'):
            self.assertEqual(self.client.post('/web/portal',content=raw,
                              headers={'Content-Type':'application/json'}).status_code,422)
        self.assertEqual(self.client.post('/web/portal',content='{}').status_code,415)
        self.assertEqual((self.people.calls,self.archive.calls),before)
        self.assertEqual(self.client.get('/web/portal/status').status_code,404)
        self.assertEqual(self.client.post('/api/portal/search',json=BODY,
                         headers={'X-API-Key':INTEGRATION}).status_code,404)

    def test_cookie_secure_flag_is_kept_with_https_and_public_assets_have_no_keys(self):
        client = TestClient(self.app,base_url='https://testserver')
        self.addCleanup(client.close)
        response = self.web('auth.entrar',{'api_key':people.KEY},client=client)
        self.assertIn('Secure',response.headers['set-cookie'])
        self.assertIn('HttpOnly',response.headers['set-cookie'])
        for path in ('/','/portal.js','/api-helper.js','/acervo.js','/portal.css','/health/live'):
            response = client.get(path)
            self.assertEqual(response.status_code,200)
            self.assertNotIn(people.KEY,response.text)
            self.assertNotIn(INTEGRATION,response.text)
            self.assertEqual(response.headers['cache-control'],'no-store')
        self.assertEqual(client.get('/portal-api.key').status_code,404)
        self.assertEqual(client.get('/config/portal-insomnia.example.json').status_code,404)

    def test_exports_remain_valid_binary_responses_through_the_common_entry(self):
        self.login_web()
        for kind,signature in (('pdf',b'%PDF-'),('xlsx',b'PK')):
            response = self.web('pessoas.exportar',{'format':kind,'filters':{'q':'FICTITIOUS'},'limit':1})
            self.assertEqual(response.status_code,200)
            self.assertTrue(response.content.startswith(signature))
            self.assertIn('attachment',response.headers['content-disposition'])
            self.assertEqual(response.headers['x-export-people'],'1')
            self.assertEqual(int(response.headers['content-length']),len(response.content))

    def test_equal_or_missing_integration_secrets_are_rejected(self):
        for key in (people.KEY, '', None):
            with self.assertRaises(ValueError):
                create_portal_gateway(api_key=people.KEY, integration_key=key)


if __name__ == '__main__':
    unittest.main()
