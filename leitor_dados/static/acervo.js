(() => {
  'use strict';
  const portal = globalThis.LeitorPortal;
  if (!portal) return;
  const $ = (id) => document.getElementById(id);
  const numbers = new Intl.NumberFormat('pt-BR');
  const state = {configured: false, active: false, overview: false, sourceLoaded: false, source: null,
    q: '', recordQuery: '', sourcePage: 0, sourceHistory: [0], sourceNext: null, page: 0, history: [0], next: null,
    requests: {}, generations: {overview: 0, sources: 0, records: 0}, lastRead: null, resumeRead: null};

  function node(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined && text !== null) element.textContent = String(text);
    return element;
  }
  function count(value) { return Number.isSafeInteger(value) && value >= 0 ? numbers.format(value) : '—'; }
  function integer(value, zero = false) {
    if (!/^\d{1,16}$/.test(String(value))) return null;
    const result = Number(value);
    return Number.isSafeInteger(result) && result >= (zero ? 0 : 1) ? result : null;
  }
  function notice(id, message) { $(id).textContent = message || ''; $(id).hidden = !message; }
  function abort(kind) {
    state.generations[kind] += 1;
    if (state.requests[kind]) state.requests[kind].abort();
    state.requests[kind] = null;
  }
  function begin(kind) {
    abort(kind);
    const controller = new AbortController();
    state.requests[kind] = controller;
    return {controller, generation: state.generations[kind]};
  }
  function current(kind, request) {
    return state.active && portal.isSignedIn() && state.generations[kind] === request.generation && !request.controller.signal.aborted;
  }
  function needsLogin(retry) {
    if (portal.isSignedIn()) return false;
    portal.requireLogin(() => { if (state.active) retry(); });
    return true;
  }
  function handleError(error, id, retry) {
    if (error.status === 401) portal.requireLogin(() => { if (state.active) retry(); });
    else notice(id, error.message || 'Não foi possível ler este trecho. Escolha outra fonte ou tente novamente.');
  }
  function resetPrivate() {
    ['overview', 'sources', 'records'].forEach(abort);
    Object.assign(state, {overview: false, sourceLoaded: false, source: null, q: '', recordQuery: '', sourcePage: 0,
      sourceHistory: [0], sourceNext: null, page: 0, history: [0], next: null, lastRead: null, resumeRead: null});
    ['acervo-source-list', 'acervo-record-list'].forEach((id) => $(id).replaceChildren());
    ['acervo-total-records', 'acervo-total-sources'].forEach((id) => { $(id).textContent = '—'; });
    ['acervo-sources-loading', 'acervo-records-loading', 'acervo-sources-pagination', 'acervo-records-pagination',
      'acervo-jump-form', 'acervo-record-search', 'acervo-record-search-clear', 'acervo-records-retry', 'acervo-integrity'].forEach((id) => { $(id).hidden = true; });
    notice('acervo-notice', ''); notice('acervo-records-notice', '');
    $('acervo-source-query').value = ''; $('acervo-source-id').value = ''; $('acervo-after-id').value = '0';
    $('acervo-record-query').value = '';
    $('acervo-source-title').textContent = 'Escolha um arquivo ao lado.';
    $('acervo-source-label').textContent = 'EXPLORE UMA FONTE';
    $('acervo-source-meta').textContent = 'A prévia preserva os campos de cada fonte, inclusive registros repetidos.';
    $('acervo-records-summary').textContent = '';
    $('acervo-live-status').textContent = '';
    $('acervo-records-empty').hidden = false;
    $('acervo-sources-empty').hidden = true;
    $('acervo-browser').hidden = true; $('acervo-login').hidden = false;
    if (state.active) {
      $('service-label').textContent = 'Análise de fontes configurada';
      $('service-state').className = 'service-state';
    }
  }
  function activate(active) {
    state.active = active;
    $('people-view').hidden = active;
    $('acervo-view').hidden = !active;
    $('people-tab').setAttribute('aria-selected', String(!active));
    $('acervo-tab').setAttribute('aria-selected', String(active));
    if (!active) {
      state.overview = false; state.sourceLoaded = false; state.resumeRead = state.lastRead;
      ['overview', 'sources', 'records'].forEach(abort);
      $('acervo-sources-loading').hidden = true; $('acervo-records-loading').hidden = true;
      $('acervo-source-submit').disabled = false;
      return;
    }
    $('acervo-login').hidden = portal.isSignedIn();
    $('acervo-browser').hidden = !portal.isSignedIn();
    if (portal.isSignedIn()) start();
  }
  function start() {
    $('acervo-login').hidden = true; $('acervo-browser').hidden = false;
    if (!state.overview) loadOverview();
    if (!state.sourceLoaded) loadSources(state.q, state.sourceHistory[state.sourcePage] || 0, state.sourcePage);
    if (state.resumeRead && state.source) {
      const read = state.resumeRead; state.resumeRead = null; loadRecords(read.sourceId, read.after, read.page, read.query);
    }
  }
  async function loadOverview() {
    const request = begin('overview');
    try {
      const response = await portal.request('/api/portal/acervo/status', {signal: request.controller.signal});
      const result = await response.json();
      if (!current('overview', request)) return;
      state.overview = result.state === 'available';
      $('acervo-total-records').textContent = count(result.total_records);
      $('acervo-total-sources').textContent = count(result.total_sources);
      $('acervo-integrity').hidden = result.verification === 'recorded';
      $('service-label').textContent = state.overview ? 'Acervo disponível para consulta' : 'Acervo indisponível no momento';
      $('service-state').className = 'service-state ' + (state.overview ? 'ready' : 'unavailable');
      if (!state.overview) notice('acervo-notice', 'O acervo não está disponível para leitura. Confira sua conexão ou tente novamente.');
    } catch (error) {
      if (!current('overview', request) || error.name === 'AbortError') return;
      $('service-label').textContent = 'Acervo indisponível no momento';
      $('service-state').className = 'service-state unavailable';
      handleError(error, 'acervo-notice', loadOverview);
    }
  }
  function sourceState(source) {
    if (!source.state) return 'Aguardando leitura';
    if (source.has_error || source.state === 'importando') return 'Importação incompleta';
    return 'Importada';
  }
  function sourceButton(source) {
    const button = node('button', 'source-choice');
    button.type = 'button';
    button.dataset.sourceId = String(source.id);
    button.setAttribute('aria-pressed', String(state.source && state.source.id === source.id));
    const top = node('span', 'source-choice-top');
    top.append(node('strong', '', 'Fonte ' + source.id), node('span', 'source-format', source.format || 'arquivo'));
    button.append(top, node('span', 'source-path', source.path),
      node('span', 'source-choice-meta', count(source.rows) + ' registros · ' + sourceState(source)));
    button.addEventListener('click', () => selectSource(source.id, source));
    return button;
  }
  async function loadSources(q = '', after = 0, page = 0) {
    if (needsLogin(() => loadSources(q, after, page))) return;
    $('acervo-source-query').value = q;
    const request = begin('sources');
    $('acervo-sources-loading').hidden = false;
    $('acervo-source-submit').disabled = true;
    $('acervo-sources-previous').disabled = true; $('acervo-sources-next').disabled = true;
    notice('acervo-notice', '');
    try {
      const response = await portal.post('/api/portal/acervo/sources', {q, after_id: after, limit: 50}, request.controller.signal);
      const result = await response.json();
      if (!current('sources', request)) return;
      const sources = Array.isArray(result.sources) ? result.sources : [];
      state.sourceLoaded = true; state.q = q; state.sourcePage = page;
      state.sourceNext = result.has_more ? integer(result.next_after_id, true) : null;
      if (page === 0) state.sourceHistory = [0];
      state.sourceHistory[page] = after;
      $('acervo-source-list').replaceChildren(...sources.map(sourceButton));
      $('acervo-sources-empty').hidden = sources.length !== 0;
      $('acervo-sources-pagination').hidden = !sources.length && !page;
      $('acervo-sources-page').textContent = 'Página ' + count(page + 1);
      $('acervo-sources-previous').disabled = page === 0;
      $('acervo-sources-next').disabled = state.sourceNext === null;
    } catch (error) {
      if (!current('sources', request) || error.name === 'AbortError') return;
      handleError(error, 'acervo-notice', () => loadSources(q, after, page));
    } finally {
      if (current('sources', request)) {
        $('acervo-sources-loading').hidden = true; $('acervo-source-submit').disabled = false;
      }
    }
  }
  function showSource(source) {
    state.source = source;
    $('acervo-source-label').textContent = 'FONTE ' + source.id;
    $('acervo-source-title').textContent = source.path || 'Fonte ' + source.id;
    $('acervo-source-meta').textContent = [String(source.format || 'arquivo').toUpperCase(),
      count(source.rows) + ' registros contabilizados', sourceState(source)].join(' · ');
    $('acervo-source-id').value = String(source.id);
    $('acervo-jump-form').hidden = false;
    $('acervo-record-search').hidden = false;
    document.querySelectorAll('.source-choice').forEach((button) => button.setAttribute('aria-pressed', String(button.dataset.sourceId === String(source.id))));
  }
  function selectSource(id, source) {
    const sourceId = integer(id);
    if (sourceId === null) { notice('acervo-notice', 'Informe um fonte_id inteiro e positivo.'); return; }
    if (needsLogin(() => selectSource(sourceId, source))) return;
    abort('records');
    state.source = source || {id: sourceId}; state.page = 0; state.history = [0]; state.next = null; state.recordQuery = ''; state.resumeRead = null;
    $('acervo-after-id').value = '0';
    $('acervo-record-query').value = ''; $('acervo-record-search-clear').hidden = true;
    showSource(state.source);
    loadRecords(sourceId, 0, 0);
  }
  function hiddenTextRecord(record) {
    if (record.text_truncated || record.binary_bytes || typeof record.data_preview !== 'string' || record.data_preview.length > 8192) return null;
    try {
      const data = JSON.parse(record.data_preview);
      if (data === null || typeof data !== 'object' || Array.isArray(data) || Object.keys(data).length !== 1 ||
          !Object.prototype.hasOwnProperty.call(data, 'texto') || typeof data.texto !== 'string') return null;
      if (data.texto === '') return 'empty';
      const text = data.texto.trim();
      if (text === 'Legal Entity Data - Basic' || text === '01 - Dados de Pessoa Física - Básico') return 'title';
      return text && /^[\s\u2014\u00b7]+$/u.test(text) && text.replace(/\s/gu, '').length >= 3 ? 'separator' : null;
    } catch (_error) { return null; }
  }
  function recordCard(record, query) {
    const card = node('article', 'archive-record');
    const heading = node('div', 'archive-record-heading');
    heading.append(node('h3', '', 'Registro ' + count(record.id)), node('span', 'source-format', record.type || 'registro'));
    card.append(heading, node('p', 'archive-record-context', 'Fonte ' + record.source_id + ' · Ordem ' + count(record.ordinal) +
      (record.table ? ' · ' + record.table : '')));
    const raw = typeof record.data_preview === 'string' ? record.data_preview.slice(0, 8192) : '';
    if (!raw) card.append(node('p', 'binary-record', record.binary_bytes ? 'Conteúdo binário · ' + count(record.binary_bytes) + ' bytes. A prévia não abre anexos.' : 'Sem conteúdo textual neste registro.'));
    else {
      let data;
      try { data = JSON.parse(raw); } catch (_error) { data = null; }
      if (data && typeof data === 'object' && !Array.isArray(data)) {
        const fields = Object.entries(data);
        const list = node('dl', 'archive-record-fields');
        fields.slice(0, 64).forEach(([key, value]) => {
          const field = node('div', 'archive-field');
          const text = value === null ? 'Não informado' : typeof value === 'object' ? JSON.stringify(value) : String(value);
          field.append(node('dt', '', key), node('dd', '', text.slice(0, 8192)));
          list.append(field);
        });
        card.append(list);
        if (fields.length > 64) card.append(node('p', 'preview-note', 'Os primeiros 64 campos estão expandidos. Veja a prévia JSON para os demais.'));
      } else card.append(node('pre', 'archive-raw', raw));
      const detail = node('details', 'archive-json');
      detail.append(node('summary', '', 'Ver prévia original'), node('pre', 'archive-raw', raw));
      card.append(detail);
      if (record.text_truncated) card.append(node('p', 'preview-note', 'Prévia limitada. O conteúdo completo permanece no banco.'));
      if (query && record.text_truncated) card.append(node('p', 'preview-note', 'A busca considera o texto completo do registro; o termo pode estar fora desta prévia.'));
    }
    return card;
  }
  async function loadRecords(sourceId, after = 0, page = 0, query = state.recordQuery) {
    if (needsLogin(() => loadRecords(sourceId, after, page, query))) return;
    if (!state.source) showSource({id: sourceId});
    const request = begin('records');
    state.recordQuery = query;
    $('acervo-record-query').value = query;
    $('acervo-record-search-clear').hidden = !query;
    state.lastRead = {sourceId, after, page, query};
    $('acervo-record-list').replaceChildren();
    $('acervo-records-empty').hidden = true; $('acervo-records-loading').hidden = false;
    $('acervo-records-loading').textContent = query ? 'Buscando neste trecho da fonte…' : 'Lendo os registros desta fonte…';
    $('acervo-records-pagination').hidden = true; $('acervo-records-retry').hidden = true;
    $('acervo-records-summary').textContent = '';
    notice('acervo-records-notice', '');
    try {
      const response = await portal.post('/api/portal/acervo/records', {source_id: sourceId, after_id: after, limit: 25, ...(query ? {q: query} : {})}, request.controller.signal);
      const result = await response.json();
      if (!current('records', request) || !state.source || state.source.id !== sourceId) return;
      if (result.source) showSource(result.source);
      const fetchedRecords = Array.isArray(result.records) ? result.records : [];
      const hiddenKinds = fetchedRecords.map(hiddenTextRecord);
      const records = fetchedRecords.filter((_record, index) => !hiddenKinds[index]);
      const hiddenCount = fetchedRecords.length - records.length;
      const onlyEmpty = hiddenKinds.every(kind => !kind || kind === 'empty');
      const hiddenSummary = hiddenCount ? count(hiddenCount) + (onlyEmpty ?
        (hiddenCount === 1 ? ' registro com texto vazio oculto.' : ' registros com texto vazio ocultos.') :
        (hiddenCount === 1 ? ' linha de texto auxiliar oculta.' : ' linhas de texto auxiliar ocultas.')) : '';
      state.page = page; state.next = result.has_more ? integer(result.next_after_id, true) : null;
      state.history[page] = after;
      $('acervo-record-list').replaceChildren(...records.map(record => recordCard(record, query)));
      $('acervo-records-pagination').hidden = !records.length && state.next === null && page === 0;
      $('acervo-records-page').textContent = (query ? 'Trecho da busca ' : 'Trecho ') + count(page + 1);
      $('acervo-records-next').textContent = query ? 'Continuar busca' : 'Próximo trecho';
      $('acervo-records-previous').disabled = page === 0;
      $('acervo-records-next').disabled = state.next === null;
      const nextLabel = query ? 'Continuar busca' : 'Próximo trecho';
      const scannedSummary = query && Number.isSafeInteger(result.scanned_rows) ? ' ' + count(result.scanned_rows) + ' registros examinados neste trecho.' : '';
      $('acervo-records-summary').textContent = (records.length ? count(records.length) + (query ? ' registros encontrados neste trecho.' : ' registros neste trecho. Os IDs podem ter intervalos entre as fontes.') + (hiddenSummary ? ' ' + hiddenSummary : '') :
        hiddenCount ? hiddenSummary + (state.next !== null ? ' Use ' + nextLabel + ' para continuar.' : ' Nenhum registro com conteúdo para exibir neste trecho.') :
          state.next !== null ? 'Nenhum resultado neste trecho. Use ' + nextLabel + ' para procurar nos próximos registros.' :
            query ? 'Nenhum resultado neste trecho. A leitura chegou ao fim da fonte.' : 'Nenhum registro encontrado depois deste ID nesta fonte.') + scannedSummary;
      if (result.scan_limited) notice('acervo-records-notice', 'A leitura deste trecho foi limitada. Use ' + nextLabel + ' para continuar.');
      $('acervo-live-status').textContent = count(records.length) + ' registros exibidos da fonte ' + sourceId + '.' + (hiddenSummary ? ' ' + hiddenSummary : '');
    } catch (error) {
      if (!current('records', request) || error.name === 'AbortError') return;
      handleError(error, 'acervo-records-notice', () => loadRecords(sourceId, after, page, query));
      $('acervo-records-retry').hidden = false;
    } finally {
      if (current('records', request)) $('acervo-records-loading').hidden = true;
    }
  }

  function applyRecordQuery(query) {
    if (!state.source) { notice('acervo-records-notice', 'Selecione uma fonte antes de buscar.'); return; }
    if (query.length > 256) { notice('acervo-records-notice', 'Use até 256 caracteres na busca.'); return; }
    state.recordQuery = query; state.history = [0]; state.page = 0; state.next = null; state.resumeRead = null;
    $('acervo-after-id').value = '0';
    loadRecords(state.source.id, 0, 0, query);
  }

  $('people-tab').addEventListener('click', () => activate(false));
  $('people-nav-link').addEventListener('click', () => activate(false));
  $('acervo-tab').addEventListener('click', () => activate(true));
  $('acervo-login-button').addEventListener('click', () => portal.requireLogin(() => { if (state.active) start(); }));
  $('acervo-source-search').addEventListener('submit', (event) => { event.preventDefault(); loadSources($('acervo-source-query').value.trim().slice(0, 128)); });
  $('acervo-source-open').addEventListener('submit', (event) => { event.preventDefault(); selectSource($('acervo-source-id').value.trim()); });
  $('acervo-record-search').addEventListener('submit', (event) => { event.preventDefault(); applyRecordQuery($('acervo-record-query').value.trim()); });
  $('acervo-record-search-clear').addEventListener('click', () => { $('acervo-record-query').value = ''; applyRecordQuery(''); });
  $('acervo-sources-next').addEventListener('click', () => { if (state.sourceNext !== null) loadSources(state.q, state.sourceNext, state.sourcePage + 1); });
  $('acervo-sources-previous').addEventListener('click', () => { if (state.sourcePage > 0) loadSources(state.q, state.sourceHistory[state.sourcePage - 1], state.sourcePage - 1); });
  $('acervo-records-next').addEventListener('click', () => { if (state.source && state.next !== null) loadRecords(state.source.id, state.next, state.page + 1); });
  $('acervo-records-previous').addEventListener('click', () => { if (state.source && state.page > 0) loadRecords(state.source.id, state.history[state.page - 1], state.page - 1); });
  $('acervo-jump-form').addEventListener('submit', (event) => {
    event.preventDefault(); const after = integer($('acervo-after-id').value.trim(), true);
    if (after === null) { notice('acervo-records-notice', 'Informe um ID inteiro a partir de zero.'); return; }
    if (state.source) { state.history = [after]; loadRecords(state.source.id, after, 0); }
  });
  $('acervo-first-page').addEventListener('click', () => { if (state.source) { state.history = [0]; $('acervo-after-id').value = '0'; loadRecords(state.source.id); } });
  $('acervo-records-retry').addEventListener('click', () => { if (state.lastRead) { const r = state.lastRead; loadRecords(r.sourceId, r.after, r.page, r.query); } });
  portal.onSession((signedIn) => { if (!signedIn) resetPrivate(); else if (state.active) start(); });
  portal.onStatus((status) => {
    const configured = Boolean(status.acervo && status.acervo.configured);
    const first = !state.configured && configured;
    state.configured = configured; $('view-switcher').hidden = !configured;
    if (first && status.state !== 'ready') activate(true);
    if (configured && status.state !== 'ready') {
      $('service-label').textContent = 'Análise de fontes configurada';
      $('service-state').className = 'service-state';
    }
  });
})();
