(() => {
  'use strict';
  const portal = globalThis.LeitorPortal;
  if (!portal) return;
  const $ = (id) => document.getElementById(id);
  const numbers = new Intl.NumberFormat('pt-BR');
  const percentages = new Intl.NumberFormat('pt-BR', {maximumFractionDigits: 1});
  const state = {configured: false, active: false, overview: false, sourceLoaded: false, source: null,
    q: '', recordQuery: '', sourcePage: 0, sourceHistory: [0], sourceNext: null, page: 0, history: [0], next: null,
    requests: {}, generations: {overview: 0, sources: 0, records: 0, global: 0}, lastRead: null, resumeRead: null,
    searchIndex: null, searchMode: 'unknown', global: newGlobalState()};

  function newGlobalState() {
    return {query: '', cursor: 0, upper: 0, totalRecords: 0, scanned: 0, skipped: 0,
      records: [], seen: new Set(), ranges: [], gapCount: 0, lastGapEnd: 0, requests: 0,
      mode: 'unknown', candidates: 0, index: null, indexUnavailable: false,
      running: false, hasMore: true, phase: 'idle', invalidCursor: false};
  }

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
    clearGlobal();
    ['overview', 'sources', 'records'].forEach(abort);
    Object.assign(state, {overview: false, sourceLoaded: false, source: null, q: '', recordQuery: '', sourcePage: 0,
      sourceHistory: [0], sourceNext: null, page: 0, history: [0], next: null, lastRead: null, resumeRead: null,
      searchIndex: null, searchMode: 'unknown'});
    clearSearchIndex();
    ['acervo-source-list', 'acervo-record-list'].forEach((id) => $(id).replaceChildren());
    ['acervo-total-records', 'acervo-total-sources'].forEach((id) => { $(id).textContent = '—'; });
    ['acervo-sources-loading', 'acervo-records-loading', 'acervo-sources-pagination', 'acervo-records-pagination',
      'acervo-jump-form', 'acervo-record-search', 'acervo-record-search-clear', 'acervo-records-retry', 'acervo-integrity'].forEach((id) => { $(id).hidden = true; });
    notice('acervo-notice', ''); notice('acervo-records-notice', '');
    $('acervo-integrity').textContent = 'A integridade global deste banco ainda não foi confirmada.';
    $('acervo-source-query').value = ''; $('acervo-source-id').value = ''; $('acervo-after-id').value = '0';
    $('acervo-record-query').value = '';
    $('acervo-source-title').textContent = 'Escolha um arquivo ao lado.';
    $('acervo-source-label').textContent = 'EXPLORE UMA FONTE';
    $('acervo-source-meta').textContent = 'A prévia preserva os campos de cada fonte, inclusive registros repetidos.';
    $('acervo-records-summary').textContent = '';
    $('acervo-live-status').textContent = '';
    $('acervo-records-empty').hidden = false;
    $('acervo-sources-empty').hidden = true;
    $('acervo-browser').hidden = true; $('acervo-global').hidden = true; $('acervo-login').hidden = false;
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
      pauseGlobal();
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
    $('acervo-login').hidden = true; $('acervo-browser').hidden = false; $('acervo-global').hidden = false;
    if (!state.overview) loadOverview();
    if (!state.sourceLoaded) loadSources(state.q, state.sourceHistory[state.sourcePage] || 0, state.sourcePage);
    if (state.resumeRead && state.source) {
      const read = state.resumeRead; state.resumeRead = null; loadRecords(read.sourceId, read.after, read.page, read.query);
    }
  }
  function indexMetadata(value) {
    const allowed = ['missing', 'building', 'ready', 'partial', 'stale', 'unavailable'];
    const result = {state: value && allowed.includes(value.state) ? value.state : 'unavailable'};
    for (const key of ['last_id', 'upper_id', 'scanned_rows', 'indexed_rows', 'hidden_rows', 'gap_rows', 'gap_count']) {
      result[key] = value && Number.isSafeInteger(value[key]) && value[key] >= 0 ? value[key] : null;
    }
    return result;
  }
  function indexIncomplete(index) {
    return !index || index.state !== 'ready' || index.gap_count > 0 || index.gap_rows > 0 ||
      (index.last_id !== null && index.upper_id !== null && index.last_id < index.upper_id);
  }
  function clearSearchIndex() {
    $('acervo-search-index').hidden = true;
    for (const id of ['acervo-index-state', 'acervo-index-description', 'acervo-index-coverage', 'acervo-index-counts']) $(id).textContent = '';
    $('acervo-index-bar').value = 0;
    $('acervo-index-bar').setAttribute('aria-valuetext', 'Cobertura do índice indisponível.');
    notice('acervo-index-warning', ''); $('acervo-index-prepare').hidden = true;
    $('acervo-search-mode').textContent = 'Busca indexada';
    $('acervo-index-refresh').disabled = false;
  }
  function renderSearchIndex() {
    const index = state.searchIndex;
    $('acervo-search-index').hidden = !index;
    $('acervo-search-mode').textContent = state.searchMode === 'scan' ? 'Busca por leitura' : 'Busca indexada';
    $('acervo-global-help').textContent = state.searchMode === 'scan' ?
      'Use pelo menos três caracteres. O modo de leitura avança por trechos e pode demorar em bases grandes. Você pode pausar e retomar.' :
      'Use pelo menos três caracteres. A busca consulta candidatos do índice e confere os registros encontrados, até 25 resultados por vez.';
    if (!index) return;
    const labels = {missing: 'Preparação necessária', building: 'Preparação em andamento', ready: 'Índice preparado',
      partial: 'Índice com cobertura parcial', stale: 'Índice precisa ser atualizado', unavailable: 'Índice indisponível'};
    $('acervo-index-state').textContent = labels[index.state];
    const usable = ['building', 'ready', 'partial'].includes(index.state);
    $('acervo-index-description').textContent = usable ?
      'O índice localiza candidatos. A consulta lê apenas esses registros para conferir o conteúdo textual.' :
      'O índice ainda não está disponível para pesquisar esta base.';
    const percent = index.upper_id > 0 && index.last_id !== null ? Math.min(100, 100 * index.last_id / index.upper_id) : 0;
    $('acervo-index-bar').value = percent;
    $('acervo-index-bar').setAttribute('aria-valuetext', percentages.format(percent) + '% dos IDs cobertos pela preparação; intervalos indisponíveis podem estar incluídos.');
    $('acervo-index-coverage').textContent = usable ? 'Cobertura aproximada do índice por IDs: ' + percentages.format(percent) + '% · ' + count(index.last_id) + ' de ' + count(index.upper_id) + '.' : '';
    $('acervo-index-counts').textContent = usable ? count(index.indexed_rows) + ' registros indexados · ' + count(index.scanned_rows) + ' registros lidos na preparação · ' + count(index.hidden_rows) + ' linhas auxiliares ocultas' : '';
    const gapWarning = index.gap_count > 0 || index.gap_rows > 0 ? ' Há trechos indisponíveis: ' + count(index.gap_count) + ' intervalo(s), com ' + count(index.gap_rows) + ' IDs. Os resultados podem estar incompletos.' : '';
    notice('acervo-index-warning', usable && indexIncomplete(index) ?
      'A busca cobre somente a parte já indexada; outros registros ainda podem estar fora dos resultados. Atualize o estado e repita a busca conforme a preparação avançar.' + gapWarning : '');
    $('acervo-index-prepare').hidden = usable;
  }
  function updateSearchIndex(value, configured) {
    state.searchMode = configured ? 'indexed' : 'scan';
    state.searchIndex = configured ? indexMetadata(value) : null;
    renderSearchIndex();
    if (configured && ['building', 'ready', 'partial'].includes(state.searchIndex.state) && state.global.indexUnavailable) {
      state.global.indexUnavailable = false; state.global.phase = 'paused'; state.global.index = state.searchIndex;
      renderGlobal(state.global);
    }
  }
  async function loadOverview() {
    const request = begin('overview');
    $('acervo-index-refresh').disabled = true;
    try {
      const response = await portal.request('/api/portal/acervo/status', {signal: request.controller.signal});
      const result = await response.json();
      if (!current('overview', request)) return;
      state.overview = result.state === 'available';
      $('acervo-total-records').textContent = count(result.total_records);
      $('acervo-total-sources').textContent = count(result.total_sources);
      updateSearchIndex(result.search_index, Object.prototype.hasOwnProperty.call(result, 'search_index'));
      const unreadable = result.cleanup && Number.isSafeInteger(result.cleanup.unreadable_rows) && result.cleanup.unreadable_rows > 0 ? result.cleanup.unreadable_rows : 0;
      $('acervo-integrity').textContent = unreadable ?
        'A cópia limpa não pôde copiar ' + count(unreadable) + ' IDs ilegíveis da origem. A busca não cobre esses intervalos; o banco original foi preservado.' :
        'A integridade global deste banco ainda não foi confirmada. Os contadores não garantem que todos os trechos estejam legíveis.';
      $('acervo-integrity').hidden = result.verification === 'recorded' && !unreadable;
      $('service-label').textContent = state.overview ? 'Acervo disponível para consulta' : 'Acervo indisponível no momento';
      $('service-state').className = 'service-state ' + (state.overview ? 'ready' : 'unavailable');
      if (!state.overview) notice('acervo-notice', 'O acervo não está disponível para leitura. Confira sua conexão ou tente novamente.');
    } catch (error) {
      if (!current('overview', request) || error.name === 'AbortError') return;
      $('service-label').textContent = 'Acervo indisponível no momento';
      $('service-state').className = 'service-state unavailable';
      handleError(error, 'acervo-notice', loadOverview);
    } finally {
      if (current('overview', request)) $('acervo-index-refresh').disabled = false;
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
      $('acervo-sources-pagination').hidden = !sources.length && !page && state.sourceNext === null;
      $('acervo-sources-empty').textContent = state.sourceNext !== null ?
        'Nenhuma fonte exibível neste trecho. Continue para consultar as próximas.' : 'Nenhuma fonte encontrada.';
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
    pauseGlobal();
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
      const serverHidden = Number.isSafeInteger(result.skipped_rows) && result.skipped_rows > 0 ? result.skipped_rows : 0;
      const hiddenCount = serverHidden + fetchedRecords.length - records.length;
      const onlyEmpty = !serverHidden && hiddenKinds.every(kind => !kind || kind === 'empty');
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
      const gapWarning = Array.isArray(result.skipped_ranges) && result.skipped_ranges.length ? 'Alguns intervalos desta fonte não puderam ser lidos e foram pulados. Os resultados podem estar incompletos. ' : '';
      if (result.scan_limited || gapWarning) notice('acervo-records-notice', gapWarning + (result.scan_limited ? 'A leitura deste trecho foi limitada. Use ' + nextLabel + ' para continuar.' : ''));
      $('acervo-live-status').textContent = count(records.length) + ' registros exibidos da fonte ' + sourceId + '.' + (hiddenSummary ? ' ' + hiddenSummary : '');
    } catch (error) {
      if (!current('records', request) || error.name === 'AbortError') return;
      handleError(error, 'acervo-records-notice', () => loadRecords(sourceId, after, page, query));
      $('acervo-records-retry').hidden = false;
    } finally {
      if (current('records', request)) $('acervo-records-loading').hidden = true;
    }
  }

  function globalCurrent(request, job) {
    return current('global', request) && state.global === job && job.running;
  }
  function renderGlobal(job) {
    $('acervo-global-progress').hidden = !job.query;
    $('acervo-global-pause').hidden = !job.running;
    $('acervo-global-resume').hidden = job.running || !job.query || !job.hasMore || job.invalidCursor || job.indexUnavailable;
    $('acervo-global-resume').textContent = job.records.length >= 25 ? 'Próximos resultados' : 'Retomar busca';
    const messages = {
      running: job.mode === 'indexed' ? 'Consultando candidatos do índice · trecho ' + count(job.requests) + '…' :
        job.mode === 'unknown' ? 'Iniciando a busca…' : 'Buscando trecho ' + count(job.requests) + ' a partir do ID ' + count(job.cursor) + '…',
      paused: 'Busca pausada. A posição e os resultados desta página foram mantidos.',
      batch: '25 resultados encontrados nesta página. Continue para procurar os próximos.',
      complete: job.mode === 'indexed' ? (indexIncomplete(job.index) || job.gapCount ?
        'Busca concluída na parte indexada. Os resultados ainda podem estar incompletos.' : 'Fim da busca no índice disponível.') :
        job.gapCount ? 'Fim da busca disponível, com trechos que não puderam ser lidos.' : 'Fim da busca disponível.',
      error: job.indexUnavailable ? 'Busca indisponível até preparar ou atualizar o índice.' : 'A busca foi interrompida neste trecho. Retome para tentar novamente.',
      invalid: 'A busca foi pausada porque o servidor não devolveu uma posição válida para continuar.',
    };
    $('acervo-global-status').textContent = messages[job.phase] || '';
    $('acervo-global-bar').hidden = job.mode === 'indexed';
    const percent = job.upper > 0 ? Math.min(100, Math.max(0, 100 * job.cursor / job.upper)) : 0;
    $('acervo-global-bar').value = percent;
    $('acervo-global-bar').setAttribute('aria-valuetext', percentages.format(percent) + '% na sequência de IDs; pode incluir intervalos pulados.');
    $('acervo-global-position').textContent = job.mode === 'indexed' ? 'A consulta confere os candidatos do índice. A cobertura da preparação é mostrada acima; a busca não representa uma nova leitura de toda a base.' :
      job.upper > 0 ? 'Posição aproximada por IDs: ' + percentages.format(percent) + '% · ' + count(job.cursor) + ' de ' + count(job.upper) + '. Inclui intervalos pulados; não é uma conferência de todos os registros.' : 'Aguardando a primeira leitura.';
    $('acervo-global-counts').textContent = (job.mode === 'indexed' ? count(job.candidates) + ' candidatos do índice examinados' : count(job.scanned) + ' registros examinados') +
      ' · ' + count(job.skipped) + ' linhas auxiliares ocultas · ' + count(job.records.length) + ' resultados nesta página';
    const gaps = job.ranges.map(range => count(range.from_id) + '–' + count(range.to_id)).join(', ');
    notice('acervo-global-gaps', job.gapCount ? 'A busca pulou ' + count(job.gapCount) + ' intervalo(s) indisponível(is)' + (gaps ? ': ' + gaps : '') + (job.gapCount > job.ranges.length ? ', entre outros' : '') + '. Os resultados podem estar incompletos.' : '');
  }
  function clearGlobal() {
    state.global.running = false;
    abort('global');
    state.global = newGlobalState();
    $('acervo-global-query').value = '';
    $('acervo-global-records').replaceChildren();
    $('acervo-global-counts').textContent = '';
    $('acervo-global-status').textContent = '';
    $('acervo-global-position').textContent = 'Aguardando a primeira leitura.';
    $('acervo-global-bar').value = 0;
    $('acervo-global-bar').hidden = false;
    $('acervo-global-bar').setAttribute('aria-valuetext', 'Aguardando a primeira leitura.');
    $('acervo-global-progress').hidden = true;
    notice('acervo-global-notice', ''); notice('acervo-global-gaps', '');
    $('acervo-global-pause').hidden = true; $('acervo-global-resume').hidden = true;
  }
  function pauseGlobal() {
    const job = state.global;
    if (!job.running) return;
    job.running = false; job.phase = 'paused';
    abort('global');
    renderGlobal(job);
  }
  function addGlobalRanges(job, ranges) {
    if (!Array.isArray(ranges)) return;
    for (const range of ranges) {
      const first = integer(range && range.from_id);
      const last = integer(range && range.to_id);
      if (first === null || last === null || last < first) {
        job.gapCount += 1;
        continue;
      }
      if (last <= job.lastGapEnd) continue;
      job.gapCount += 1; job.lastGapEnd = last;
      if (job.ranges.length < 8) job.ranges.push({from_id: first, to_id: last});
    }
  }
  function globalRecordCard(record, query) {
    const card = recordCard(record, query);
    const source = record.source;
    if (source && integer(source.id) !== null) {
      const origin = node('div', 'global-record-source');
      origin.append(node('p', '', 'Fonte ' + source.id + ' · ' + (source.path || 'Arquivo de origem')));
      const open = node('button', 'text-button', 'Explorar esta fonte'); open.type = 'button';
      open.addEventListener('click', () => {
        selectSource(source.id, source);
        const overview = $('acervo-source-title');
        if (typeof overview.scrollIntoView === 'function') overview.scrollIntoView({block: 'start', behavior: 'smooth'});
      });
      origin.append(open); card.append(origin);
    }
    return card;
  }
  function globalCheckpoint(job) {
    // An expired session may retry its search intent, never restore old cards.
    return {query: job.query, cursor: job.cursor, upper: job.upper, totalRecords: job.totalRecords,
      scanned: job.scanned, skipped: job.skipped, ranges: job.ranges.map(range => ({...range})),
      gapCount: job.gapCount, lastGapEnd: job.lastGapEnd, hasMore: job.hasMore, requests: job.requests,
      mode: job.mode, candidates: job.candidates, index: job.index ? {...job.index} : null};
  }
  function restoreGlobal(checkpoint) {
    if (!state.active) return;
    state.global = {...newGlobalState(), ...checkpoint};
    $('acervo-global-query').value = checkpoint.query;
    $('acervo-global-records').replaceChildren();
    runGlobal();
  }
  async function runGlobal() {
    if (!state.active) return;
    const job = state.global;
    if (!job.query || job.running || !job.hasMore || job.invalidCursor || job.indexUnavailable) return;
    if (needsLogin(() => restoreGlobal(globalCheckpoint(job)))) return;
    if (job.records.length >= 25) { job.records = []; job.seen = new Set(); $('acervo-global-records').replaceChildren(); }
    const sourceReading = !$('acervo-records-loading').hidden;
    abort('records'); $('acervo-records-loading').hidden = true;
    if (sourceReading && state.lastRead) {
      notice('acervo-records-notice', 'A consulta desta fonte foi pausada durante a busca global. Você pode tentar este trecho novamente.');
      $('acervo-records-retry').hidden = false;
    }
    const request = begin('global');
    job.running = true; job.phase = 'running';
    notice('acervo-global-notice', '');
    try {
      while (globalCurrent(request, job) && job.hasMore && job.records.length < 25) {
        const after = job.cursor;
        job.requests += 1;
        renderGlobal(job);
        const response = await portal.post('/api/portal/acervo/search', {q: job.query, after_id: after, limit: 25 - job.records.length}, request.controller.signal);
        const result = await response.json();
        if (!globalCurrent(request, job)) return;
        if ((job.mode === 'indexed' || state.searchMode === 'indexed') && result.mode !== 'indexed') {
          job.running = false; job.phase = 'error'; job.indexUnavailable = true;
          notice('acervo-global-notice', 'A resposta não corresponde à busca indexada configurada. Atualize o portal e prepare o índice; a leitura completa não será iniciada.');
          renderGlobal(job);
          return;
        }
        if (result.mode === 'indexed') {
          job.mode = 'indexed'; job.index = indexMetadata(result.index);
          updateSearchIndex(job.index, true);
          if (!['building', 'ready', 'partial'].includes(job.index.state)) {
            job.running = false; job.phase = 'error'; job.indexUnavailable = true;
            notice('acervo-global-notice', 'Prepare o índice no servidor com scripts/indexar_acervo.py e atualize o estado antes de pesquisar.');
            renderGlobal(job);
            return;
          }
        } else job.mode = 'scan';
        const next = result.has_more ? integer(result.next_after_id, true) : null;
        const position = integer(result.cursor_position, true);
        const upper = integer(result.upper_id, true);
        const fetched = Array.isArray(result.records) ? result.records : [];
        if ((result.has_more && (next === null || next <= after || next !== position)) || position === null || position < after || upper === null ||
            position > upper || fetched.length > 25 - job.records.length || result.query !== job.query) {
          job.invalidCursor = true; job.phase = 'invalid'; job.running = false;
          notice('acervo-global-notice', 'Não foi possível continuar com segurança a partir da posição recebida. Inicie uma nova busca.');
          renderGlobal(job);
          return;
        }
        let hidden = 0;
        for (const record of fetched) {
          if (hiddenTextRecord(record)) { hidden += 1; continue; }
          if (job.seen.has(record.id)) continue;
          job.seen.add(record.id); job.records.push(record);
          $('acervo-global-records').append(globalRecordCard(record, job.query));
        }
        job.scanned += Number.isSafeInteger(result.scanned_rows) && result.scanned_rows > 0 ? result.scanned_rows : 0;
        job.candidates += Number.isSafeInteger(result.candidate_rows) && result.candidate_rows >= 0 ? result.candidate_rows :
          job.mode === 'indexed' && Number.isSafeInteger(result.scanned_rows) && result.scanned_rows > 0 ? result.scanned_rows : 0;
        job.skipped += (Number.isSafeInteger(result.skipped_rows) && result.skipped_rows > 0 ? result.skipped_rows : 0) + hidden;
        addGlobalRanges(job, result.skipped_ranges);
        job.cursor = result.has_more ? next : position;
        job.upper = upper; job.totalRecords = result.total_records;
        job.hasMore = Boolean(result.has_more);
        renderGlobal(job);
        // Yield between bounded windows so Pause and navigation remain usable.
        if (job.hasMore && job.records.length < 25) await new Promise(resolve => setTimeout(resolve, 0));
      }
      if (!globalCurrent(request, job)) return;
      job.running = false; job.phase = job.hasMore ? 'batch' : 'complete';
      renderGlobal(job);
    } catch (error) {
      if (!globalCurrent(request, job) || error.name === 'AbortError') return;
      job.running = false; job.phase = 'error';
      if (job.mode === 'indexed' && state.searchIndex && ['missing', 'stale', 'unavailable'].includes(state.searchIndex.state)) job.indexUnavailable = true;
      renderGlobal(job);
      if (error.status === 401) {
        const checkpoint = globalCheckpoint(job);
        portal.requireLogin(() => restoreGlobal(checkpoint));
      } else notice('acervo-global-notice', (error.message || 'Não foi possível ler este trecho. Retome a busca para tentar novamente.') +
        (job.indexUnavailable ? ' Prepare a busca no servidor com scripts/indexar_acervo.py e atualize o estado.' : ''));
    }
  }
  function applyGlobalQuery(query) {
    if (query.length < 3 || query.length > 256) { notice('acervo-global-notice', 'Informe de 3 a 256 caracteres para buscar em todas as fontes.'); return; }
    if (needsLogin(() => applyGlobalQuery(query))) return;
    clearGlobal();
    state.global.query = query; state.global.mode = state.searchMode; state.global.index = state.searchIndex;
    $('acervo-global-query').value = query;
    runGlobal();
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
  $('acervo-global-form').addEventListener('submit', (event) => { event.preventDefault(); applyGlobalQuery($('acervo-global-query').value.trim()); });
  $('acervo-global-pause').addEventListener('click', pauseGlobal);
  $('acervo-global-resume').addEventListener('click', runGlobal);
  $('acervo-global-clear').addEventListener('click', clearGlobal);
  $('acervo-index-refresh').addEventListener('click', () => { if (!needsLogin(loadOverview)) loadOverview(); });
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
