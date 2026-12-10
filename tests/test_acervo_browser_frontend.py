"""Execute both real portal scripts with fictitious source/record responses."""
from html.parser import HTMLParser
import json
from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "leitor_dados" / "static"
NODE = shutil.which("node")


class Ids(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = []

    def handle_starttag(self, tag, attrs):
        self.ids.extend(value for key, value in attrs if key == "id")


HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const [portalPath, archivePath, idsJSON, mode] = process.argv.slice(2);
const all = [];
class Element {
  constructor(id = '') {
    this.id = id; this._text = ''; this.className = ''; this.hidden = false;
    this.value = ''; this.disabled = false; this.open = false;
    this.attributes = {}; this.listeners = {}; this.children = []; this.dataset = {};
    all.push(this);
  }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map(child => child.textContent || '').join(' '); }
  set innerHTML(value) { throw Error('Untrusted HTML must never be rendered: ' + value); }
  addEventListener(name, callback) { (this.listeners[name] ||= []).push(callback); }
  setAttribute(key, value) { this.attributes[key] = String(value); }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this._text = ''; this.children = [...children]; }
  querySelector() { return new Element(); }
  focus() {}
  reset() {}
  showModal() { this.open = true; }
  close() { this.open = false; (this.listeners.close || []).forEach(fn => fn()); }
}
const elements = new Map(JSON.parse(idsJSON).map(id => [id, new Element(id)]));
const get = id => { assert.ok(elements.has(id), 'Actual HTML must contain ' + id); return elements.get(id); };
const calls = [];
let signedIn = mode !== 'auth';
let denyNext = false;
let failQueryOnce = false;
let holdNext = false;
let holdOverview = false;
let holdSources = false;
const metadataReleases = [];
let release;
const sources = [
  {id: 1, path: '<img src=x onerror=alert(1)>.csv', format: 'csv', state: 'carregado', rows: 28, has_error: false},
  {id: 2, path: 'Fictitious second.txt', format: 'text', state: 'importando', rows: 2, has_error: true},
  {id: 3, path: 'Fictitious unavailable.xlsx', format: 'xlsx', state: 'carregado', rows: 1, has_error: false},
];
const record = (source, id) => ({id, source_id: source.id, ordinal: id, table: '', type: 'registro',
  data_preview: JSON.stringify({'campo': source.id === 1 ? '<script>PRIVATE_FAKE_VALUE</script>' : 'SECOND_SOURCE_VALUE', 'zero': '0001'}),
  binary_bytes: 0, text_truncated: false});
const ok = value => ({ok: true, json: async () => value});
const error = (status, detail) => ({ok: false, status, json: async () => ({detail})});
const document = {
  getElementById: get,
  querySelectorAll(selector) { return selector === '.source-choice' ? all.filter(el => el.className === 'source-choice') : []; },
  createElement(tag) { return new Element(tag); },
  createDocumentFragment() { return new Element('fragment'); },
};
const context = {
  document, AbortController, URL, console,
  setTimeout() { throw new Error('The browser must not poll the archive.'); },
  fetch: async (path, options = {}) => {
    const body = options.body ? JSON.parse(options.body) : null;
    calls.push({path, body, signal: options.signal, method: options.method});
    if (path === '/api/portal/status') return ok({state: mode === 'disabled' ? 'ready' : 'disabled', auth_required: !signedIn,
      indexed_documents: 42, ...(mode === 'disabled' ? {} : {acervo: {configured: true}})});
    if (path === '/api/portal/session') {
      if (options.method === 'POST') signedIn = true;
      else signedIn = false;
      return ok({authenticated: signedIn});
    }
    assert.equal(options.credentials, 'same-origin');
    if (!signedIn) return error(401, 'Entre com sua chave.');
    if (path === '/api/portal/acervo/status') {
      const result = {state: 'available', total_records: 503012345, total_sources: 4, verification: 'unconfirmed'};
      if (holdOverview) { holdOverview = false; return new Promise(resolve => metadataReleases.push(() => resolve(ok(result)))); }
      return ok(result);
    }
    assert.equal(options.method, 'POST');
    if (path === '/api/portal/acervo/sources') {
      const result = {sources: body.after_id ? [{...sources[0], id: 4, path: 'Fictitious final.csv'}] : sources,
        has_more: !body.after_id, next_after_id: body.after_id ? null : 3};
      if (holdSources) { holdSources = false; return new Promise(resolve => metadataReleases.push(() => resolve(ok(result)))); }
      return ok(result);
    }
    assert.equal(path, '/api/portal/acervo/records');
    assert.equal(body.limit, 25);
    if (mode === 'empty-text') {
      const empty = (id, data_preview = '{"texto":""}', extra = {}) => ({...record(sources[0], id), data_preview, ...extra});
      return ok({source: sources[0], records: !body.after_id ? [empty(101), empty(102, ' { "texto": "" } ')] : [
        empty(103), empty(104, '{"texto":"","outro":"FICTITIOUS_VALUE"}'), empty(105, '{"texto":" "}'),
        empty(106, '{"texto":'), empty(107, '{"texto":""}', {text_truncated: true}),
        empty(108, '{"texto":""}', {binary_bytes: 20}), empty(109, '{"texto":"0"}'),
      ], has_more: !body.after_id, next_after_id: !body.after_id ? 102 : null});
    }
    if (mode === 'decorative-text') {
      const item = (id, value, extra = {}) => ({...record(sources[0], id), data_preview: JSON.stringify({texto: value}), ...extra});
      const titles = ['Legal Entity Data - Basic', '01 - Dados de Pessoa Física - Básico'];
      const records = !body.after_id ? [item(101, ''), item(102, ' ' + titles[0] + '\n'), item(103, titles[1]),
        item(104, '——————'), item(105, '······'), item(106, ' \t— · —\n')] : [
        item(201, ' '), item(202, titles[0] + ' additional'), item(203, titles[1].toLowerCase()),
        item(204, '— detalhe'), item(205, '· Bairro'), item(206, '---'), item(207, '•'),
        item(208, titles[0], {data_preview: JSON.stringify({texto: titles[0], outro: 'FICTITIOUS'})}),
        item(209, titles[0], {binary_bytes: 8}), item(210, titles[1], {text_truncated: true}),
        item(211, titles[0], {data_preview: '{"texto":'}), item(212, 0), item(213, '—'), item(214, '·'),
        item(215, '——'), item(216, '· ·'),
      ];
      return ok({source: sources[0], records, has_more: !body.after_id, next_after_id: !body.after_id ? 108 : null});
    }
    if (denyNext) { denyNext = false; signedIn = false; return error(401, 'Entre com sua chave.'); }
    if (body.source_id === 3) return error(503, 'Este trecho está indisponível. Escolha outra fonte ou outro ID.');
    const source = sources.find(source => source.id === body.source_id);
    if (body.q) {
      if (failQueryOnce) { failQueryOnce = false; return error(503, 'Trecho temporariamente indisponível.'); }
      const result = {source, records: body.after_id === 2000 ? [{...record(source, 3000), data_preview: '{"texto":"PREVIEW_WITHOUT_TERM"}', text_truncated: true}] : [],
        query: body.q, scanned_rows: body.after_id === 4000 ? 2 : 2000, scan_limited: body.after_id !== 4000,
        has_more: body.after_id !== 4000, next_after_id: body.after_id === 4000 ? null : body.after_id === 2000 ? 4000 : 2000};
      if (holdNext) {
        holdNext = false;
        const stale = {...result, records: [{...record(source, 500), data_preview: '{"texto":"STALE_QUERY_RESULT"}'}]};
        return new Promise(resolve => { release = () => resolve(ok(stale)); });
      }
      return ok(result);
    }
    const result = {source, records: [record(source, source.id * 10 + (body.after_id ? 2 : 0))],
      has_more: source.id === 1 && !body.after_id, next_after_id: source.id === 1 && !body.after_id ? 10 : null};
    if (holdNext) { holdNext = false; return new Promise(resolve => { release = () => resolve(ok(result)); }); }
    return ok(result);
  },
};
async function settle() { await new Promise(resolve => setImmediate(resolve)); await new Promise(resolve => setImmediate(resolve)); }
async function fire(id, event = 'click') { for (const fn of get(id).listeners[event] || []) fn({preventDefault() {}}); await settle(); }
async function choose(id) { get('acervo-source-id').value = String(id); await fire('acervo-source-open', 'submit'); }
async function searchRecords(query) { get('acervo-record-query').value = query; await fire('acervo-record-search', 'submit'); }
async function login() { get('access-key').value = 'FICTITIOUS_ACCESS_KEY_ONLY'; await fire('login-form', 'submit'); }
(async () => {
  vm.runInNewContext(fs.readFileSync(portalPath, 'utf8'), context, {filename: portalPath});
  vm.runInNewContext(fs.readFileSync(archivePath, 'utf8'), context, {filename: archivePath});
  await settle();
  if (mode === 'disabled') {
    assert.equal(calls.length, 1);
    assert.equal(get('view-switcher').hidden, true);
    return;
  }
  assert.equal(get('acervo-view').hidden, false);
  assert.equal(get('people-view').hidden, true);
  if (mode === 'auth') {
    assert.deepEqual(calls.map(call => call.path), ['/api/portal/status']);
    assert.equal(get('acervo-login').hidden, false);
    await fire('acervo-login-button');
    assert.equal(get('login-dialog').open, true);
    await login();
  }
  assert.match(get('acervo-total-records').textContent, /503\.012\.345/);
  assert.equal(get('acervo-integrity').hidden, false);
  assert.equal(get('acervo-source-list').children.length, 3);
  assert.equal(calls.filter(call => call.path.endsWith('/records')).length, 0);
  if (mode === 'browse') {
    await choose(1);
    assert.match(get('acervo-record-list').textContent, /Registro 10/);
    assert.match(get('acervo-record-list').textContent, /<script>PRIVATE_FAKE_VALUE<\/script>/);
    assert.match(get('acervo-source-title').textContent, /<img src=x/);
    await fire('acervo-records-next');
    assert.match(get('acervo-record-list').textContent, /Registro 12/);
    await fire('acervo-records-previous');
    assert.match(get('acervo-record-list').textContent, /Registro 10/);
    get('acervo-after-id').value = '99'; await fire('acervo-jump-form', 'submit');
    assert.equal(calls.filter(call => call.path.endsWith('/records')).at(-1).body.after_id, 99);
    await choose(2);
    assert.match(get('acervo-record-list').textContent, /SECOND_SOURCE_VALUE/);
    assert.doesNotMatch(get('acervo-record-list').textContent, /PRIVATE_FAKE_VALUE/);
    await fire('acervo-sources-next');
    assert.match(get('acervo-source-list').textContent, /Fictitious final/);
    await fire('acervo-sources-previous');
    assert.equal(calls.filter(call => call.path.endsWith('/sources')).at(-1).body.after_id, 0);
    get('acervo-source-query').value = 'Fictitious second'; await fire('acervo-source-search', 'submit');
    assert.equal(calls.filter(call => call.path.endsWith('/sources')).at(-1).body.q, 'Fictitious second');
    assert.ok(calls.every(call => !call.path.includes('?')));
    await fire('people-tab'); assert.equal(get('acervo-view').hidden, true);
    await fire('acervo-tab'); assert.equal(get('acervo-view').hidden, false);
  }
  if (mode === 'empty-text') {
    await choose(1);
    assert.equal(get('acervo-record-list').children.length, 0);
    assert.match(get('acervo-records-summary').textContent, /2 registros com texto vazio ocultos/);
    assert.equal(get('acervo-records-pagination').hidden, false);
    assert.equal(get('acervo-records-next').disabled, false);
    await fire('acervo-records-next');
    assert.equal(calls.filter(call => call.path.endsWith('/records')).at(-1).body.after_id, 102);
    assert.equal(get('acervo-record-list').children.length, 6);
    assert.doesNotMatch(get('acervo-record-list').textContent, /Registro 103/);
    for (const id of [104, 105, 106, 107, 108, 109]) assert.match(get('acervo-record-list').textContent, new RegExp('Registro ' + id));
    assert.match(get('acervo-records-summary').textContent, /6 registros neste trecho/);
    assert.match(get('acervo-records-summary').textContent, /1 registro com texto vazio oculto/);
    assert.equal(get('acervo-records-next').disabled, true);
    await fire('acervo-records-previous');
    assert.equal(calls.filter(call => call.path.endsWith('/records')).at(-1).body.after_id, 0);
    assert.equal(get('acervo-record-list').children.length, 0);
  }
  if (mode === 'decorative-text') {
    await choose(1);
    assert.equal(get('acervo-record-list').children.length, 0);
    assert.match(get('acervo-records-summary').textContent, /6 linhas de texto auxiliar ocultas/);
    assert.equal(get('acervo-records-next').disabled, false);
    await fire('acervo-records-next');
    assert.equal(calls.filter(call => call.path.endsWith('/records')).at(-1).body.after_id, 108);
    assert.equal(get('acervo-record-list').children.length, 16);
    for (let id = 201; id <= 216; id++) assert.match(get('acervo-record-list').textContent, new RegExp('Registro ' + id));
    assert.equal(get('acervo-records-next').disabled, true);
  }
  if (mode === 'record-search') {
    await choose(1);
    await searchRecords('needle');
    const searchRequest = calls.filter(call => call.path.endsWith('/records')).at(-1);
    assert.equal(searchRequest.body.source_id, 1);
    assert.equal(searchRequest.body.q, 'needle');
    assert.equal(searchRequest.body.after_id, 0);
    assert.equal(get('acervo-record-list').children.length, 0);
    assert.match(get('acervo-records-summary').textContent, /Nenhum resultado neste trecho/);
    assert.doesNotMatch(get('acervo-records-summary').textContent, /fim da fonte/);
    assert.equal(get('acervo-records-next').disabled, false);
    assert.equal(get('acervo-records-next').textContent, 'Continuar busca');
    const beforeNext = calls.filter(call => call.path.endsWith('/records')).length;
    await settle();
    assert.equal(calls.filter(call => call.path.endsWith('/records')).length, beforeNext, 'No automatic source-wide scan');
    await fire('acervo-records-next');
    assert.equal(calls.filter(call => call.path.endsWith('/records')).at(-1).body.after_id, 2000);
    assert.equal(calls.filter(call => call.path.endsWith('/records')).at(-1).body.q, 'needle');
    assert.match(get('acervo-record-list').textContent, /Registro 3\.000/);
    assert.match(get('acervo-record-list').textContent, /termo pode estar fora desta prévia/);
    await fire('people-tab'); await fire('acervo-tab');
    assert.equal(calls.filter(call => call.path.endsWith('/records')).at(-1).body.q, 'needle');
    assert.equal(calls.filter(call => call.path.endsWith('/records')).at(-1).body.after_id, 2000);
    await fire('acervo-records-next');
    assert.equal(calls.filter(call => call.path.endsWith('/records')).at(-1).body.after_id, 4000);
    assert.equal(get('acervo-records-next').disabled, true);
    assert.match(get('acervo-records-summary').textContent, /leitura chegou ao fim da fonte/);
    await fire('acervo-records-previous');
    assert.equal(calls.filter(call => call.path.endsWith('/records')).at(-1).body.after_id, 2000);
    await searchRecords('different');
    assert.equal(calls.filter(call => call.path.endsWith('/records')).at(-1).body.after_id, 0);
    assert.equal(get('acervo-records-previous').disabled, true);
    failQueryOnce = true; await searchRecords('retry-query');
    assert.equal(get('acervo-records-retry').hidden, false);
    await fire('acervo-records-retry');
    assert.equal(calls.filter(call => call.path.endsWith('/records')).at(-1).body.q, 'retry-query');
    denyNext = true; await searchRecords('reauth-query');
    assert.equal(get('login-dialog').open, true);
    await login();
    assert.equal(calls.filter(call => call.path.endsWith('/records')).at(-1).body.q, 'reauth-query');
    await fire('acervo-record-search-clear');
    assert.equal(calls.filter(call => call.path.endsWith('/records')).at(-1).body.after_id, 0);
    assert.equal(calls.filter(call => call.path.endsWith('/records')).at(-1).body.q, undefined);
    assert.equal(get('acervo-record-query').value, '');
    await searchRecords('before-source-change'); await choose(2);
    assert.equal(calls.filter(call => call.path.endsWith('/records')).at(-1).body.source_id, 2);
    assert.equal(calls.filter(call => call.path.endsWith('/records')).at(-1).body.q, undefined);
    assert.ok(calls.every(call => !call.path.includes('?')));
  }
  if (mode === 'query-stale') {
    await choose(1);
    holdNext = true; await searchRecords('old-query');
    const pending = calls.filter(call => call.path.endsWith('/records')).at(-1);
    await searchRecords('new-query');
    assert.equal(pending.signal.aborted, true);
    release(); await settle();
    assert.equal(get('acervo-record-query').value, 'new-query');
    assert.equal(get('acervo-record-list').children.length, 0);
    assert.doesNotMatch(get('acervo-record-list').textContent, /STALE_QUERY_RESULT/);
    assert.match(get('acervo-records-summary').textContent, /Nenhum resultado neste trecho/);
    await fire('session-button');
    assert.equal(get('acervo-record-query').value, '');
    assert.equal(get('acervo-record-search').hidden, true);
  }
  if (mode === 'stale') {
    holdNext = true; await choose(1);
    const held = calls.filter(call => call.path.endsWith('/records')).at(-1);
    await choose(2);
    assert.equal(held.signal.aborted, true);
    release(); await settle();
    assert.match(get('acervo-record-list').textContent, /SECOND_SOURCE_VALUE/);
    assert.doesNotMatch(get('acervo-record-list').textContent, /PRIVATE_FAKE_VALUE/);
    holdNext = true; await choose(1);
    await fire('session-button'); release(); await settle();
    assert.equal(get('acervo-record-list').children.length, 0);
    assert.equal(get('acervo-source-list').children.length, 0);
    assert.equal(get('acervo-total-records').textContent, '—');
    assert.equal(get('acervo-source-id').value, '');
    assert.equal(get('acervo-live-status').textContent, '');
    assert.equal(get('acervo-browser').hidden, true);
  }
  if (mode === 'metadata-stale') {
    holdOverview = true; holdSources = true;
    await fire('people-tab'); await fire('acervo-tab');
    assert.equal(metadataReleases.length, 2);
    const metadata = calls.filter(call => call.path === '/api/portal/acervo/status' || call.path === '/api/portal/acervo/sources').slice(-2);
    await fire('session-button');
    assert.ok(metadata.every(call => call.signal.aborted));
    metadataReleases.forEach(resolve => resolve()); await settle();
    assert.equal(get('acervo-source-list').children.length, 0);
    assert.equal(get('acervo-total-records').textContent, '—');
    assert.equal(get('acervo-total-sources').textContent, '—');
    assert.equal(get('acervo-browser').hidden, true);
  }
  if (mode === 'failure') {
    await choose(3);
    assert.match(get('acervo-records-notice').textContent, /indisponível/);
    assert.equal(get('acervo-records-retry').hidden, false);
    assert.equal(get('acervo-records-summary').textContent, '');
    await choose(2);
    assert.equal(get('acervo-records-notice').hidden, true);
    assert.match(get('acervo-record-list').textContent, /SECOND_SOURCE_VALUE/);
    denyNext = true; await choose(1);
    assert.equal(get('login-dialog').open, true);
    assert.equal(get('acervo-record-list').children.length, 0);
    await login();
    assert.match(get('acervo-record-list').textContent, /PRIVATE_FAKE_VALUE/);
  }
  if (mode === 'auth') {
    await choose(2);
    assert.match(get('acervo-record-list').textContent, /SECOND_SOURCE_VALUE/);
    assert.equal(get('access-key').value, '');
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""


@unittest.skipUnless(NODE, "Node.js necessário para executar a interface real.")
class AcervoBrowserFrontendTests(unittest.TestCase):
    def run_mode(self, mode):
        parser = Ids()
        parser.feed((STATIC / "portal.html").read_text(encoding="utf-8"))
        self.assertEqual(len(parser.ids), len(set(parser.ids)), "IDs HTML devem ser únicos")
        completed = subprocess.run([NODE, "-", str(STATIC / "portal.js"), str(STATIC / "acervo.js"),
                                    json.dumps(parser.ids), mode], input=HARNESS, capture_output=True,
                                   text=True, encoding="utf-8", timeout=15)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)

    def test_acervo_disabled_preserves_the_existing_portal_boot(self):
        self.run_mode("disabled")

    def test_source_selection_keyset_pages_jump_and_untrusted_fields_render_as_text(self):
        self.run_mode("browse")

    def test_late_record_responses_cannot_replace_another_source_or_restore_logout_data(self):
        self.run_mode("stale")

    def test_corrupt_page_is_an_error_and_expired_authentication_retries_selected_source(self):
        self.run_mode("failure")

    def test_late_source_and_counter_responses_do_not_restore_private_metadata_after_logout(self):
        self.run_mode("metadata-stale")

    def test_acervo_only_mode_uses_the_real_login_without_a_people_index(self):
        self.run_mode("auth")

    def test_empty_text_records_are_hidden_without_losing_the_server_cursor_or_other_content(self):
        self.run_mode("empty-text")

    def test_only_exact_text_titles_and_decorative_separators_are_hidden(self):
        self.run_mode("decorative-text")

    def test_record_query_stays_in_selected_source_and_preserves_bounded_search_cursors(self):
        self.run_mode("record-search")

    def test_changed_query_aborts_old_result_and_logout_clears_the_search(self):
        self.run_mode("query-stale")


if __name__ == "__main__":
    unittest.main()
