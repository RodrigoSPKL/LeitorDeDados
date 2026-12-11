"""The importable native-client examples exercise both existing authenticated APIs."""
import json
from pathlib import Path
import re
import unittest

from fastapi.testclient import TestClient

from leitor_dados.portal_gateway import create_portal_gateway
from tests import test_acervo_portal_api as archives
from tests import test_portal_api as people


COLLECTION = Path(__file__).resolve().parents[1] / 'config' / 'portal-insomnia.example.json'


class FakeIndexedAcervo(archives.FakeAcervo):
    def global_search(self, **options):
        self.calls.append(('global_search', options))
        return {'records': [], 'query': options['q'], 'mode': 'indexed',
                'has_more': False, 'next_after_id': None, 'index': {'state': 'ready'}}


class PortalInsomniaCollectionTests(unittest.TestCase):
    def test_import_examples_authenticate_both_apis_without_browser_and_logout_revokes_them(self):
        collection = json.loads(COLLECTION.read_text(encoding='utf-8'))
        values = {row['key']: row['value'] for row in collection['variable']}
        self.assertEqual(values['api_key'], '')
        self.assertEqual(values['base_url'], 'http://127.0.0.1:18080')
        self.assertTrue(collection['info']['schema'].endswith('/v2.1.0/collection.json'))
        values['api_key'] = people.KEY + '_INTEGRATION'
        auth = {row['key']: row['value'] for row in collection['auth']['apikey']}
        self.assertEqual(auth, {'key': 'X-API-Key', 'value': '{{api_key}}', 'in': 'header'})
        requests = [item['request'] for group in collection['item'] for item in group['item']]

        def render(text):
            return re.sub(r'\{\{(\w+)\}\}', lambda match: values[match[1]], text)

        def call(client, request):
            url = render(request['url'])
            self.assertTrue(url.startswith(values['base_url'] + '/'))
            self.assertNotIn('?', url)
            path = url[len(values['base_url']):]
            self.assertEqual(path, '/api/portal')
            self.assertEqual(request['method'], 'POST')
            options = {}
            if 'body' in request:
                self.assertIn({'key': 'Content-Type', 'value': 'application/json'}, request['header'])
                options['json'] = json.loads(render(request['body']['raw']))
            return client.request(request['method'], path, headers={auth['key']: render(auth['value'])}, **options)

        action = lambda r: json.loads(r['body']['raw'])['acao']
        sign_in = next(r for r in requests if action(r) == 'auth.entrar')
        sign_out = next(r for r in requests if action(r) == 'auth.sair')
        examples = [r for r in requests if r is not sign_in and r is not sign_out]
        private = [r for r in examples if action(r) not in {'saude', 'status'}]
        archive, persons = FakeIndexedAcervo(), people.FakeSearch()
        app = create_portal_gateway(api_key=people.KEY, integration_key=values['api_key'],
                                    store=persons, acervo_store=archive)
        with TestClient(app) as client:
            for request in private:
                self.assertEqual(call(client, request).status_code, 401)
            self.assertEqual(persons.calls, [])
            self.assertEqual(archive.calls, [])
            response = call(client, sign_in)
            self.assertEqual(response.status_code, 200)
            self.assertIn('httponly', response.headers['set-cookie'].lower())
            self.assertNotIn(people.KEY, response.headers['set-cookie'])
            for request in examples:
                with self.subTest(method=request['method'], endpoint=request['url']):
                    response = call(client, request)
                    self.assertEqual(response.status_code, 200, response.text[:100] if response.status_code != 200 else '')
                    self.assertEqual(response.headers['cache-control'], 'no-store')
            self.assertFalse(client.post('/api/portal', json={'acao':'status','dados':{}},
                                         headers={'X-API-Key': values['api_key']}).json()['auth_required'])
            self.assertTrue(any(item[0] == 'global_search' for item in archive.calls))
            self.assertTrue(persons.calls)
            self.assertEqual(call(client, sign_out).status_code, 200)
            for request in private:
                self.assertEqual(call(client, request).status_code, 401)


if __name__ == '__main__':
    unittest.main()
