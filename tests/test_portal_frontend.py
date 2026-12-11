"""Exercise the actual portal boot script against IDs parsed from its HTML."""
from html.parser import HTMLParser
import json
from pathlib import Path
import shutil
import subprocess
import unittest
from leitor_dados.portal_api_helper import OPERATIONS


ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "leitor_dados" / "static"
NODE = shutil.which("node")


class _Ids(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = []

    def handle_starttag(self, tag, attrs):
        for key, value in attrs:
            if key == "id" and value:
                self.ids.append(value)


HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const [sourcePath, serializedIds, mode, operationsJSON] = process.argv.slice(2);
const operations = JSON.parse(operationsJSON);
class Element {
  constructor(id = '') {
    this.id = id;
    this.textContent = '';
    this.className = '';
    this.hidden = false;
    this.disabled = false;
    this.open = false;
    this.value = '';
    this.attributes = {};
    this.listeners = {};
    this.children = [];
  }
  addEventListener(name, callback) { (this.listeners[name] ||= []).push(callback); }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = [...children]; }
  querySelector() { return new Element(); }
  focus() {}
  showModal() { this.open = true; }
  close() { this.open = false; (this.listeners.close || []).forEach(handler => handler()); }
}
const elements = new Map(JSON.parse(serializedIds).map(id => [id, new Element(id)]));
const missingIds = [];
const fetchCalls = [];
let people = [];
let denySearch = mode === 'expired';
const document = {
  getElementById(id) {
    const result = elements.get(id);
    if (!result) missingIds.push(id);
    return result || null;
  },
  querySelectorAll() { return []; },
  createElement(tag) { return new Element(tag); },
  createDocumentFragment() { return new Element('fragment'); },
};
const context = {
  document, AbortController, URL, console,
  setTimeout() { throw new Error('Ready status must not schedule polling.'); },
  fetch: async (path, options) => {
    assert.equal(path, '/web/portal', 'Every browser operation must use its common BFF');
    assert.equal(options.method, 'POST');
    const envelope = JSON.parse(options.body);
    assert.deepEqual(Object.keys(envelope).sort(), ['acao', 'dados']);
    const operation = operations[envelope.acao];
    assert.ok(operation, 'Known operation');
    path = operation.path;
    options = {...options, method: operation.method, body: JSON.stringify(envelope.dados)};
    fetchCalls.push({path, options});
    if (path === '/api/portal/status') {
      return {ok: true, json: async () => ({state: 'ready', auth_required: mode !== 'expired', indexed_documents: 42})};
    }
    if (path === '/api/portal/session' && options.method === 'POST') {
      assert.equal(JSON.parse(options.body).api_key, 'FICTITIOUS_ACCESS_KEY_ONLY');
      denySearch = false;
      return {ok: true};
    }
    assert.equal(path, '/api/portal/search');
    assert.equal(options.method, 'POST');
    assert.equal(options.credentials, 'same-origin');
    assert.equal(JSON.parse(options.body).filters.q, 'Pessoa');
    if (denySearch) return {ok: false, status: 401};
    return {ok: true, json: async () => ({people, has_more: false, next_cursor: null})};
  },
};
async function settle() {
  await new Promise(resolve => setImmediate(resolve));
  await new Promise(resolve => setImmediate(resolve));
}
async function submit() {
  const handlers = elements.get('search-form').listeners.submit;
  assert.ok(handlers && handlers.length, 'The real search form should have a submit listener.');
  handlers.forEach(handler => handler({preventDefault() {}}));
  await settle();
}
(async () => {
  const helperPath = sourcePath.replace(/portal\.js$/, 'api-helper.js');
  vm.runInNewContext(fs.readFileSync(helperPath, 'utf8'), context, {filename: helperPath});
  vm.runInNewContext(fs.readFileSync(sourcePath, 'utf8'), context, {filename: sourcePath});
  await settle();
  assert.deepEqual(missingIds, [], 'All IDs used during boot must exist in the actual HTML.');
  assert.match(elements.get('service-label').textContent, /^Base disponível/);
  assert.match(elements.get('service-label').textContent, /42 documentos/);
  assert.match(elements.get('service-state').className, /ready/);
  assert.equal(elements.get('session-label').textContent, mode === 'expired' ? 'Sair' : 'Entrar');
  assert.deepEqual(fetchCalls.map(call => call.path), ['/api/portal/status'], 'Boot must not list people automatically.');
  if (mode === 'search') {
    elements.get('query').value = 'Pessoa';
    people = [{documento: '00000000001', nome: 'Pessoa de Teste', telefones: [], enderecos: [], auxilios: []}];
    await submit();
    assert.equal(elements.get('live-status').textContent, '1 pessoa nesta página.');
    assert.equal(elements.get('results-title').textContent, 'Pessoa encontrada');
    people = [...people, {...people[0], documento: '00000000002'}];
    await submit();
    assert.equal(elements.get('live-status').textContent, '2 pessoas nesta página.');
    assert.equal(elements.get('results-title').textContent, 'Pessoas encontradas');
    assert.equal(elements.get('next-button').disabled, true);
    assert.equal(elements.get('previous-button').disabled, true);
    assert.deepEqual(missingIds, []);
  }
  if (mode === 'expired') {
    elements.get('query').value = 'Pessoa';
    people = [{documento: '00000000001', nome: 'Pessoa de Teste', telefones: [], enderecos: [], auxilios: []}];
    await submit();
    assert.equal(elements.get('login-dialog').open, true, 'An expired session opens the login dialog');
    assert.equal(context.LeitorPortal.isSignedIn(), false);
    assert.equal(elements.get('session-label').textContent, 'Entrar');
    assert.equal(elements.get('results-list').children.length, 0);
    assert.deepEqual(fetchCalls.map(call => call.path), ['/api/portal/status', '/api/portal/search']);
    elements.get('access-key').value = 'FICTITIOUS_ACCESS_KEY_ONLY';
    await Promise.all(elements.get('login-form').listeners.submit.map(handler => handler({preventDefault() {}})));
    await settle();
    assert.equal(elements.get('login-dialog').open, false);
    assert.equal(elements.get('access-key').value, '');
    assert.equal(context.LeitorPortal.isSignedIn(), true);
    assert.equal(elements.get('live-status').textContent, '1 pessoa nesta página.');
    assert.deepEqual(fetchCalls.map(call => call.path), [
      '/api/portal/status', '/api/portal/search', '/api/portal/session', '/api/portal/search',
    ], 'Login retries the pending people search without an archive request');
    assert.deepEqual(missingIds, []);
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


@unittest.skipUnless(NODE, "Node.js não está disponível para executar o JavaScript do portal.")
class PortalFrontendTests(unittest.TestCase):
    def run_frontend(self, mode):
        parser = _Ids()
        parser.feed((STATIC / "portal.html").read_text(encoding="utf-8"))
        result = subprocess.run(
            [NODE, "-", str(STATIC / "portal.js"), json.dumps(parser.ids), mode,
             json.dumps({name: {'path': op.path, 'method': op.method} for name, op in OPERATIONS.items()})],
            input=HARNESS, capture_output=True, text=True, encoding="utf-8", timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_boot_uses_real_html_ids_and_refreshes_service_status(self):
        self.run_frontend("boot")

    def test_search_reports_singular_and_plural_without_counting_the_whole_filter(self):
        self.run_frontend("search")

    def test_expired_search_session_opens_login_and_retries_without_unhandled_rejection(self):
        self.run_frontend("expired")


if __name__ == "__main__":
    unittest.main()
