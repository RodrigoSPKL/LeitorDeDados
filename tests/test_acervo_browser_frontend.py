"""Execute both real portal scripts with fictitious source/record responses."""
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
const [portalPath, archivePath, idsJSON, mode, operationsJSON] = process.argv.slice(2);
const operations = JSON.parse(operationsJSON);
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
let failOverview = mode === 'service-ready';
const metadataReleases = [];
let release;
let globalHoldConsumed = false;
let globalAuthExpired = false;
let globalRelease;
let indexState = mode === 'global-index-partial' ? 'building' : mode === 'global-index-missing' ? 'missing' : 'ready';
let indexLast = indexState === 'building' ? 4000 : 10000;
function indexStatus() {
  return {state: indexState, last_id: indexLast, upper_id: 10000, scanned_rows: indexLast,
    indexed_rows: Math.max(0, indexLast - 100), hidden_rows: 100,
    gap_rows: indexState === 'partial' ? 2000 : 0, gap_count: indexState === 'partial' ? 1 : 0};
}
const sources = [
  {id: 1, path: '<img src=x onerror=alert(1)>.csv', format: 'csv', state: 'carregado', rows: 28, has_error: false},
  {id: 2, path: 'Fictitious second.txt', format: 'text', state: 'importando', rows: 2, has_error: true},
  {id: 3, path: 'Fictitious unavailable.xlsx', format: 'xlsx', state: 'carregado', rows: 1, has_error: false},
];
const record = (source, id) => ({id, source_id: source.id, ordinal: id, table: '', type: 'registro',
  data_preview: JSON.stringify({'campo': source.id === 1 ? '<script>PRIVATE_FAKE_VALUE</script>' : 'SECOND_SOURCE_VALUE', 'zero': '0001'}),
  binary_bytes: 0, text_truncated: false});
function globalResult(body) {
  const after = body.after_id;
  const result = {records: [], query: body.q, scanned_rows: 2000, skipped_rows: 0, skipped_ranges: [],
    has_more: true, next_after_id: after + 2000, last_examined: after + 2000,
    cursor_position: after + 2000, upper_id: 10000, total_records: 10000, scan_limited: true};
  if (mode.startsWith('global-index-')) {
    if (body.q === 'LEGACY') return result;
    const index = indexStatus();
    const limited = index.state === 'building';
    return {...result, mode: 'indexed', index, candidate_rows: limited ? 0 : after ? 1 : 2,
      scanned_rows: 20000, records: limited || !after ? [] : [{...record(sources[1], 8000), source: sources[1]}],
      has_more: !limited && !after, next_after_id: limited || after ? null : 5000,
      cursor_position: limited ? index.last_id : after ? 10000 : 5000, upper_id: index.last_id,
      last_examined: limited ? null : after ? 8000 : 4000, skipped_rows: 0, scan_limited: !limited && !after};
  }
  if (mode === 'global-invalid') return body.q === 'MISMATCH' ? {...result, next_after_id: 2000, cursor_position: 1000} :
    body.q === 'OUTSIDE' ? {...result, next_after_id: 10001, cursor_position: 2000} :
      {...result, next_after_id: after, cursor_position: after, scanned_rows: 0};
  if (mode === 'global-gaps') {
    result.upper_id = 4000; result.total_records = 4000;
    if (body.q === 'all-excluded') result.skipped_rows = 2000;
    else if (!after) {
      result.scanned_rows = 0; result.last_examined = null;
      result.skipped_ranges = [{from_id: 1, to_id: 2000, reason: 'unreadable_lot'}];
    } else {
      result.skipped_rows = 2;
      result.records = [{...record(sources[0], 3000), source: sources[0], data_preview: '{"texto":""}'}];
    }
    if (after) { result.has_more = false; result.next_after_id = null; }
    return result;
  }
  if (after === 0) result.skipped_rows = 2;
  if (after === 2000 || after === 4000) {
    const amount = after === 2000 ? 3 : 22;
    assert.equal(body.limit, after === 2000 ? 25 : 22, 'Request only the remaining visible result budget');
    result.records = Array.from({length: amount}, (_, index) => {
      const source = sources[index % 2];
      return {...record(source, after + 100 + index), source};
    });
    if (after === 4000) result.skipped_rows = 1;
  }
  if (after >= 8000) { result.has_more = false; result.next_after_id = null; }
  return result;
}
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
  setTimeout(callback, delay) {
    if (!mode.startsWith('global-')) throw new Error('The browser must not poll the archive.');
    assert.equal(delay, 0, 'Yielding between bounded requests does not schedule periodic polling');
    return setTimeout(callback, delay);
  },
  fetch: async (path, options = {}) => {
    assert.equal(path, '/web/portal', 'Every browser operation must use its common BFF');
    assert.equal(options.method, 'POST');
    const envelope = JSON.parse(options.body);
    assert.deepEqual(Object.keys(envelope).sort(), ['acao', 'dados']);
    const operation = operations[envelope.acao];
    assert.ok(operation, 'Known operation');
    path = operation.path;
    options = {...options, method: operation.method, body: JSON.stringify(envelope.dados)};
    const body = options.body ? JSON.parse(options.body) : null;
    calls.push({path, body, signal: options.signal, method: options.method});
    if (path === '/api/portal/status') return ok({state: ['disabled', 'service-ready'].includes(mode) ? 'ready' :
      mode === 'service-missing' ? 'missing' : 'disabled', auth_required: !signedIn,
      indexed_documents: 42, ...(mode === 'disabled' ? {} : {acervo: {configured: true}})});
    if (path === '/api/portal/session') {
      if (options.method === 'POST') signedIn = true;
      else signedIn = false;
      return ok({authenticated: signedIn});
    }
    assert.equal(options.credentials, 'same-origin');
    if (!signedIn) return error(401, 'Entre com sua chave.');
    if (path === '/api/portal/acervo/status') {
      const result = {state: 'available', total_records: 503012345, total_sources: 4, verification: 'unconfirmed',
        ...(mode.startsWith('global-index-') ? {search_index: indexStatus()} : {})};
      if (mode === 'cleaned-partial') Object.assign(result, {verification: 'recorded', cleanup: {unreadable_rows: 55}});
      const response = failOverview ? error(503, 'Acervo temporariamente indisponível.') : ok(result);
      if (holdOverview) { holdOverview = false; return new Promise(resolve => metadataReleases.push(() => resolve(response))); }
      return response;
    }
    assert.equal(options.method, 'POST');
    if (path === '/api/portal/acervo/sources') {
      if (mode === 'hidden-sources') return ok({sources: body.after_id ? [{...sources[0], id: 201}] : [],
        has_more: !body.after_id, next_after_id: body.after_id ? null : 200, scan_limited: !body.after_id});
      const result = {sources: body.after_id ? [{...sources[0], id: 4, path: 'Fictitious final.csv'}] : sources,
        has_more: !body.after_id, next_after_id: body.after_id ? null : 3};
      if (holdSources) { holdSources = false; return new Promise(resolve => metadataReleases.push(() => resolve(ok(result)))); }
      return ok(result);
    }
    if (path === '/api/portal/acervo/search') {
      assert.ok(mode.startsWith('global-'));
      assert.ok(body.limit > 0 && body.limit <= 25);
      assert.deepEqual(Object.keys(body).sort(), ['after_id', 'limit', 'q']);
      if (mode.startsWith('global-index-') && ['missing', 'stale', 'unavailable'].includes(indexState)) return error(503,
        'O índice de busca do acervo não está disponível. Execute scripts/indexar_acervo.py no Linux; a varredura lenta não será iniciada.');
      if (mode === 'global-index-auth' && body.after_id === 5000 && !globalAuthExpired) {
        globalAuthExpired = true; signedIn = false; return error(401, 'Entre com sua chave.');
      }
      if (mode === 'global-auth' && body.after_id === 2000 && !globalAuthExpired) {
        globalAuthExpired = true; signedIn = false; return error(401, 'Entre com sua chave.');
      }
      const result = globalResult(body);
      if ((mode === 'global-pause' && body.after_id === 2000 && !globalHoldConsumed) ||
          (mode === 'global-stale' && ['old-query', 'logout-query'].includes(body.q))) {
        globalHoldConsumed = true;
        return new Promise(resolve => { globalRelease = () => resolve(ok({...result,
          records: [{...record(sources[0], 700), source: sources[0], data_preview: '{"texto":"STALE_GLOBAL_RESULT"}'}]})); });
      }
      return ok(result);
    }
    assert.equal(path, '/api/portal/acervo/records');
    assert.equal(body.limit, 25);
    if (mode === 'server-source') return ok({source: sources[0], records: [], skipped_rows: 2000,
      skipped_ranges: [{from_id: 1, to_id: 100, reason: 'unreadable_lot'}], has_more: !body.after_id,
      next_after_id: body.after_id ? null : 2000, scanned_rows: 2000, scan_limited: true});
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
async function globalSearch(query) { get('acervo-global-query').value = query; await fire('acervo-global-form', 'submit'); }
const globalCalls = () => calls.filter(call => call.path === '/api/portal/acervo/search');
async function waitFor(predicate) {
  for (let index = 0; index < 200; index++) {
    if (predicate()) return;
    await new Promise(resolve => setTimeout(resolve, 1));
  }
  throw Error('Timed out waiting for sequential browser activity');
}
(async () => {
  const helperPath = portalPath.replace(/portal\.js$/, 'api-helper.js');
  vm.runInNewContext(fs.readFileSync(helperPath, 'utf8'), context, {filename: helperPath});
  vm.runInNewContext(fs.readFileSync(portalPath, 'utf8'), context, {filename: portalPath});
  vm.runInNewContext(fs.readFileSync(archivePath, 'utf8'), context, {filename: archivePath});
  await settle();
  for (const id of ['initial-state', 'hero-title', 'acervo-integrity', 'acervo-global-title', 'acervo-search-index',
      'acervo-index-title', 'acervo-index-state', 'acervo-index-refresh', 'acervo-index-description',
      'acervo-index-bar', 'acervo-index-coverage', 'acervo-index-counts', 'acervo-index-warning',
      'acervo-index-prepare', 'acervo-global-status', 'acervo-global-position']) {
    assert.equal(elements.has(id), false, 'Removed presentation must not remain in the HTML: ' + id);
  }
  if (mode === 'disabled') {
    assert.equal(calls.length, 1);
    assert.equal(get('view-switcher').hidden, true);
    return;
  }
  if (mode === 'service-missing') {
    assert.equal(get('acervo-view').hidden, false);
    assert.match(get('service-state').className, /\bready\b/);
    assert.match(get('service-label').textContent, /^Acervo disponível/);
    await fire('people-tab');
    assert.equal(get('people-view').hidden, false);
    assert.equal(get('acervo-view').hidden, true);
    assert.match(get('service-state').className, /\bunavailable\b/);
    assert.equal(get('service-label').textContent, 'Índice de pessoas não encontrado');
    assert.doesNotMatch(get('service-label').textContent, /Acervo disponível/);
    await fire('acervo-tab');
    assert.match(get('service-state').className, /\bready\b/);
    assert.match(get('service-label').textContent, /^Acervo disponível/);
    await fire('people-nav-link');
    assert.match(get('service-state').className, /\bunavailable\b/);
    assert.equal(get('service-label').textContent, 'Índice de pessoas não encontrado');
    assert.equal(calls.filter(call => call.path === '/api/portal/status').length, 1,
      'Switching tabs must restore the actual people status without rereading the database');
    return;
  }
  if (mode === 'service-ready') {
    assert.equal(get('people-view').hidden, false);
    assert.match(get('service-state').className, /\bready\b/);
    assert.match(get('service-label').textContent, /^Base disponível.*42 documentos/);
    assert.equal(calls.filter(call => call.path === '/api/portal/acervo/status').length, 0);
    await fire('acervo-tab');
    assert.match(get('service-state').className, /\bunavailable\b/);
    assert.match(get('service-label').textContent, /^Acervo indisponível/);
    await fire('people-tab');
    assert.match(get('service-state').className, /\bready\b/);
    assert.match(get('service-label').textContent, /^Base disponível.*42 documentos/);
    failOverview = false; holdOverview = true;
    await fire('acervo-tab');
    assert.equal(metadataReleases.length, 1);
    const pending = calls.filter(call => call.path === '/api/portal/acervo/status').at(-1);
    await fire('people-tab');
    assert.equal(pending.signal.aborted, true);
    metadataReleases[0](); await settle();
    assert.match(get('service-state').className, /\bready\b/);
    assert.match(get('service-label').textContent, /^Base disponível.*42 documentos/,
      'A late inactive archive response cannot paint its availability over the people status');
    await fire('acervo-tab');
    assert.match(get('service-state').className, /\bready\b/);
    assert.match(get('service-label').textContent, /^Acervo disponível/);
    await fire('people-tab');
    assert.match(get('service-label').textContent, /^Base disponível.*42 documentos/);
    assert.equal(calls.filter(call => call.path === '/api/portal/status').length, 1);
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
  if (mode === 'cleaned-partial') {
    assert.doesNotMatch(get('acervo-view').textContent, /55 IDs ilegíveis/);
    await fire('session-button');
    assert.equal(get('acervo-total-records').textContent, '—');
    assert.equal(get('acervo-total-sources').textContent, '—');
    assert.equal(get('acervo-source-list').children.length, 0);
    return;
  }
  if (mode === 'hidden-sources') {
    assert.equal(get('acervo-source-list').children.length, 0);
    assert.equal(get('acervo-sources-pagination').hidden, false);
    assert.equal(get('acervo-sources-next').disabled, false);
    await fire('acervo-sources-next');
    const sourceCalls = calls.filter(call => call.path === '/api/portal/acervo/sources');
    assert.equal(sourceCalls.at(-1).body.after_id, 200);
    assert.equal(get('acervo-source-list').children.length, 1);
    return;
  }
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
  if (mode === 'server-source') {
    await choose(1);
    assert.equal(get('acervo-record-list').children.length, 0);
    assert.match(get('acervo-records-summary').textContent, /2\.000 linhas de texto auxiliar ocultas/);
    assert.equal(get('acervo-records-next').disabled, false);
    assert.match(get('acervo-records-notice').textContent, /intervalos desta fonte não puderam ser lidos/);
    await fire('acervo-records-next');
    assert.equal(calls.filter(call => call.path.endsWith('/records')).at(-1).body.after_id, 2000);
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
  if (mode === 'global-sequence') {
    await globalSearch('GLOBAL_NEEDLE');
    await waitFor(() => globalCalls().length === 3 && get('acervo-global-pause').hidden);
    assert.deepEqual(globalCalls().map(call => call.body.after_id), [0, 2000, 4000]);
    assert.equal(get('acervo-global-records').children.length, 25);
    assert.match(get('acervo-global-counts').textContent, /6\.000 registros examinados/);
    assert.match(get('acervo-global-counts').textContent, /3 linhas auxiliares ocultas/);
    assert.match(get('acervo-global-records').textContent, /Fonte 2 · Fictitious second/);
    assert.match(get('acervo-global-records').textContent, /<script>PRIVATE_FAKE_VALUE<\/script>/);
    assert.equal(get('acervo-global-bar').value, 60);
    assert.equal(get('acervo-global-resume').textContent, 'Próximos resultados');
    await fire('acervo-global-resume');
    await waitFor(() => globalCalls().length === 5 && get('acervo-global-pause').hidden);
    assert.equal(get('acervo-global-records').children.length, 0);
    assert.match(get('acervo-global-counts').textContent, /0 resultados nesta página/);
    assert.equal(get('acervo-global-resume').hidden, true);
    assert.ok(globalCalls().every(call => call.body.q === 'GLOBAL_NEEDLE' && !call.path.includes('?')));
  }
  if (mode === 'global-pause') {
    await globalSearch('GLOBAL_NEEDLE');
    await waitFor(() => globalCalls().length === 2);
    const pending = globalCalls()[1];
    await fire('acervo-global-pause');
    assert.equal(pending.signal.aborted, true);
    assert.equal(get('acervo-global-pause').hidden, true);
    assert.equal(get('acervo-global-resume').hidden, false);
    const releaseOld = globalRelease;
    await fire('acervo-global-resume');
    await waitFor(() => globalCalls().length === 4 && get('acervo-global-pause').hidden);
    assert.deepEqual(globalCalls().map(call => call.body.after_id), [0, 2000, 2000, 4000]);
    releaseOld(); await settle();
    assert.equal(get('acervo-global-records').children.length, 25);
    assert.doesNotMatch(get('acervo-global-records').textContent, /STALE_GLOBAL_RESULT/);
    assert.match(get('acervo-global-counts').textContent, /6\.000 registros examinados/);
  }
  if (mode === 'global-gaps') {
    await globalSearch('GAPS');
    await waitFor(() => globalCalls().length === 2 && get('acervo-global-pause').hidden);
    assert.equal(get('acervo-global-records').children.length, 0);
    assert.equal(get('acervo-global-gaps').hidden, false);
    assert.match(get('acervo-global-gaps').textContent, /1–2\.000/);
    assert.match(get('acervo-global-counts').textContent, /3 linhas auxiliares ocultas/);
    await globalSearch('all-excluded');
    await waitFor(() => globalCalls().length === 4 && get('acervo-global-pause').hidden);
    assert.equal(get('acervo-global-records').children.length, 0);
    assert.match(get('acervo-global-counts').textContent, /4\.000 linhas auxiliares ocultas/);
    assert.equal(get('acervo-global-gaps').hidden, true);
    assert.equal(get('acervo-global-resume').hidden, true);
  }
  if (mode === 'global-invalid') {
    await globalSearch('INVALID');
    await waitFor(() => get('acervo-global-notice').hidden === false);
    assert.equal(globalCalls().length, 1, 'No loop when a server cursor fails to advance');
    assert.equal(get('acervo-global-resume').hidden, true);
    assert.match(get('acervo-global-notice').textContent, /posição recebida/);
    for (const query of ['MISMATCH', 'OUTSIDE']) {
      const previous = globalCalls().length;
      await globalSearch(query);
      await waitFor(() => get('acervo-global-notice').hidden === false);
      assert.equal(globalCalls().length, previous + 1);
      assert.equal(get('acervo-global-resume').hidden, true);
    }
  }
  if (mode === 'global-stale') {
    await globalSearch('old-query');
    await waitFor(() => globalCalls().length === 1);
    const old = globalCalls()[0]; const releaseOld = globalRelease;
    await globalSearch('fresh-query');
    await waitFor(() => get('acervo-global-records').children.length === 25);
    releaseOld(); await settle();
    assert.equal(old.signal.aborted, true);
    assert.doesNotMatch(get('acervo-global-records').textContent, /STALE_GLOBAL_RESULT/);
    await globalSearch('logout-query');
    const logoutPending = globalCalls().at(-1);
    await fire('session-button'); globalRelease(); await settle();
    assert.equal(logoutPending.signal.aborted, true);
    assert.equal(get('acervo-global-records').children.length, 0);
    assert.equal(get('acervo-global-query').value, '');
    assert.equal(get('acervo-global-counts').textContent, '');
    assert.equal(get('acervo-global').hidden, true);
  }
  if (mode === 'global-auth') {
    await globalSearch('GLOBAL_NEEDLE');
    await waitFor(() => get('login-dialog').open);
    assert.equal(get('acervo-global-records').children.length, 0);
    await login();
    await waitFor(() => get('acervo-global-records').children.length === 25);
    assert.deepEqual(globalCalls().map(call => call.body.after_id), [0, 2000, 2000, 4000]);
    assert.equal(get('acervo-global-query').value, 'GLOBAL_NEEDLE');
    assert.match(get('acervo-global-counts').textContent, /6\.000 registros examinados/);
    assert.equal(get('access-key').value, '');
  }
  if (mode === 'global-index-ready') {
    assert.equal(get('acervo-search-mode').textContent, 'Busca indexada');
    await globalSearch('INDEXED');
    await waitFor(() => globalCalls().length === 2 && get('acervo-global-pause').hidden);
    assert.deepEqual(globalCalls().map(call => call.body.after_id), [0, 5000]);
    assert.equal(get('acervo-global-records').children.length, 1);
    assert.match(get('acervo-global-counts').textContent, /3 candidatos do índice examinados/);
    assert.doesNotMatch(get('acervo-global-counts').textContent, /40\.000 registros examinados/);
    assert.equal(get('acervo-global-bar').hidden, true);
    assert.equal(get('acervo-global-resume').hidden, true);
    assert.equal(get('acervo-search-mode').textContent, 'Busca indexada');
    holdOverview = true;
    await fire('people-tab'); await fire('acervo-tab');
    assert.equal(metadataReleases.length, 1);
    await fire('session-button'); metadataReleases[0](); await settle();
    assert.equal(get('acervo-global-counts').textContent, '');
    assert.equal(get('acervo-total-records').textContent, '—');
    assert.equal(get('acervo-global-records').children.length, 0);
    assert.equal(get('acervo-source-list').children.length, 0);
  }
  if (mode === 'global-index-partial') {
    assert.equal(get('acervo-search-mode').textContent, 'Busca indexada');
    await globalSearch('PREFIX');
    await waitFor(() => globalCalls().length === 1 && get('acervo-global-pause').hidden);
    assert.equal(get('acervo-global-records').children.length, 0);
    assert.match(get('acervo-global-counts').textContent, /0 candidatos do índice examinados/);
    assert.equal(get('acervo-global-resume').hidden, true);
    assert.equal(get('acervo-global-bar').hidden, true);
    indexState = 'partial'; indexLast = 10000;
    const statusCalls = calls.filter(call => call.path === '/api/portal/acervo/status').length;
    await globalSearch('GAPS');
    await waitFor(() => globalCalls().length === 3 && get('acervo-global-pause').hidden);
    assert.deepEqual(globalCalls().map(call => call.body.after_id), [0, 0, 5000]);
    assert.equal(get('acervo-global-records').children.length, 1);
    assert.match(get('acervo-global-counts').textContent, /3 candidatos do índice examinados/);
    assert.doesNotMatch(get('acervo-global-counts').textContent, /busca concluída|todos os registros/i);
    assert.equal(calls.filter(call => call.path === '/api/portal/acervo/status').length, statusCalls,
      'Fresh queries update their internal index state without polling a presentation panel');
  }
  if (mode === 'global-index-missing') {
    assert.equal(get('acervo-search-mode').textContent, 'Busca indexada');
    await globalSearch('ab');
    assert.equal(globalCalls().length, 0);
    assert.match(get('acervo-global-notice').textContent, /3 a 256/);
    for (const state of ['missing', 'stale', 'unavailable']) {
      indexState = state;
      const before = globalCalls().length;
      await globalSearch('MISSING-' + state);
      await waitFor(() => globalCalls().length === before + 1 && get('acervo-global-pause').hidden);
      assert.equal(globalCalls().length, before + 1);
      assert.match(get('acervo-global-notice').textContent, /scripts\/indexar_acervo\.py/);
      assert.equal(get('acervo-global-resume').hidden, true);
      assert.equal(calls.filter(call => call.path.endsWith('/records')).length, 0, 'No raw record scan fallback');
    }
    indexState = 'building'; indexLast = 2000;
    await globalSearch('PREFIX');
    await waitFor(() => globalCalls().length === 4 && get('acervo-global-pause').hidden);
    assert.match(get('acervo-global-counts').textContent, /0 candidatos do índice examinados/);
    assert.equal(get('acervo-global-records').children.length, 0);
    assert.equal(globalCalls().at(-1).body.after_id, 0);
    indexState = 'ready'; indexLast = 10000;
    await globalSearch('LEGACY');
    await waitFor(() => globalCalls().length === 5 && get('acervo-global-pause').hidden);
    assert.match(get('acervo-global-notice').textContent, /resposta não corresponde/);
    assert.equal(get('acervo-global-resume').hidden, true);
  }
  if (mode === 'global-index-auth') {
    await globalSearch('INDEXED');
    await waitFor(() => get('login-dialog').open);
    await login();
    await waitFor(() => globalCalls().length === 3 && get('acervo-global-pause').hidden);
    assert.deepEqual(globalCalls().map(call => call.body.after_id), [0, 5000, 5000]);
    assert.match(get('acervo-global-counts').textContent, /3 candidatos do índice examinados/);
    assert.equal(get('acervo-global-records').children.length, 1);
    assert.equal(get('acervo-global-bar').hidden, true);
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
                                    json.dumps(parser.ids), mode,
                                    json.dumps({name: {'path': op.path, 'method': op.method} for name, op in OPERATIONS.items()})], input=HARNESS, capture_output=True,
                                   text=True, encoding="utf-8", timeout=15)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)

    def test_acervo_disabled_preserves_the_existing_portal_boot(self):
        self.run_mode("disabled")

    def test_source_selection_keyset_pages_jump_and_untrusted_fields_render_as_text(self):
        self.run_mode("browse")

    def test_missing_people_index_remains_unavailable_after_browsing_available_archive(self):
        self.run_mode("service-missing")

    def test_ready_people_status_survives_archive_failure_and_late_inactive_responses(self):
        self.run_mode("service-ready")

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

    def test_global_search_automatically_sequences_bounded_windows_until_one_results_page(self):
        self.run_mode("global-sequence")

    def test_global_pause_resume_reuses_only_the_last_completed_cursor_and_ignores_old_responses(self):
        self.run_mode("global-pause")

    def test_global_gap_progress_and_all_suppressed_rows_do_not_claim_complete_readability(self):
        self.run_mode("global-gaps")

    def test_global_search_stops_when_a_cursor_does_not_advance(self):
        self.run_mode("global-invalid")

    def test_global_query_changes_and_logout_cannot_restore_stale_private_results(self):
        self.run_mode("global-stale")

    def test_global_expired_session_resumes_the_query_after_authentication(self):
        self.run_mode("global-auth")

    def test_source_browsing_shows_server_suppression_counts_and_unreadable_intervals(self):
        self.run_mode("server-source")

    def test_indexed_search_reports_candidate_work_and_clears_index_metadata_on_logout(self):
        self.run_mode("global-index-ready")

    def test_index_building_and_partial_queries_keep_cursors_without_rendering_technical_panels(self):
        self.run_mode("global-index-partial")

    def test_missing_index_never_falls_back_to_scanning_and_a_fresh_query_uses_prepared_search(self):
        self.run_mode("global-index-missing")

    def test_expired_indexed_search_keeps_its_mode_and_candidate_cursor_after_login(self):
        self.run_mode("global-index-auth")

    def test_cleanup_metadata_is_not_rendered_and_private_records_clear_on_logout(self):
        self.run_mode("cleaned-partial")

    def test_source_pages_with_only_hidden_sources_keep_the_server_continuation(self):
        self.run_mode("hidden-sources")


if __name__ == "__main__":
    unittest.main()
