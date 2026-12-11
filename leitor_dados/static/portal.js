









(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const {call} = globalThis.LeitorAPI;
  const fields = ['documento', 'nome', 'telefone', 'cep', 'uf', 'cidade', 'bairro', 'endereco'];
  const labels = {q: 'Pesquisa', documento: 'Documento', nome: 'Nome', telefone: 'Telefone', cep: 'CEP', uf: 'Estado', cidade: 'Cidade', bairro: 'Bairro', endereco: 'Endereço'};
  const numberFormat = new Intl.NumberFormat('pt-BR');
  const extensionListeners = {session: [], status: []};
  let sessionRevision = 0;
  const state = {filters: null, people: [], history: [null], page: 0, next: null, controller: null, generation: 0, signedIn: false, pending: null, status: null, exportController: null, detailController: null, loginController: null, peopleLoading: false, peopleSearched: false, peopleFailed: false, peopleHasMore: null, peopleTotalMatches: null};
  const serviceStatus = {active: 'people', people: {label: 'Verificando disponibilidade', kind: ''}, acervo: {label: 'Análise de fontes não configurada', kind: ''}};

  // Resultados das duas APIs na mesma lista. A segunda API lê um lote por vez.
  const ARCHIVE_PAGE_SIZE = 25;
  const ARCHIVE_INDEX_STATES = new Set(['building', 'ready', 'partial']);
  const archive = {job: null, detailOpen: false};
  // Exportações além do lote carregado exigem uma capacidade explicitamente
  // autorizada pelo backend. Não se percorrem os cursores de busca para exportar.
  const EXPORT_ACTION = 'resultados.exportar';

  function archiveCount(value) {
    return Number.isSafeInteger(value) && value >= 0 ? numberFormat.format(value) : '—';
  }

  function archiveInteger(value) {
    if (!/^\d{1,16}$/.test(String(value))) return null;
    const parsed = Number(value);
    return Number.isSafeInteger(parsed) && parsed >= 0 ? parsed : null;
  }

  // Contrato opcional de contagem das BUSCAS, não do status geral.
  // total_matches deve contar somente os resultados exportáveis da consulta
  // atual; total_matches_exact confirma a exatidão e a cobertura completa.
  function exactSearchCount(result, loaded) {
    if (result?.total_matches_exact !== true) return null;
    const count = archiveInteger(result.total_matches);
    return count !== null && count >= loaded ? count : null;
  }

  function archiveQuery(filters) {
    // O endpoint fontes.buscar recebe q, e não o objeto filters de pessoas.buscar.
    const priority = ['q', 'documento', 'telefone', 'nome', 'cep', 'endereco', 'bairro', 'cidade', 'uf'];
    const selected = priority.find(key => {
      const value = String(filters[key] || '').trim();
      return value.length >= 3 && value.length <= 256;
    });
    if (!selected) return {query: '', scope: 'O acervo exige um termo de 3 a 256 caracteres.'};
    const query = String(filters[selected]).trim();
    const others = Object.keys(filters).filter(key => key !== selected);
    const scope = 'Busca textual no acervo: ' + query + (others.length ?
      ' · Os demais filtros se aplicam somente à busca de pessoas.' : '');
    return {query, scope};
  }

  function closeArchiveDetail() {
    if (!archive.detailOpen) return;
    archive.detailOpen = false;
    closeDialog('person-dialog');
    $('person-content').replaceChildren();
  }

  function resetArchiveSearch() {
    const previous = archive.job;
    archive.job = null;
    if (previous && previous.controller) previous.controller.abort();
    closeArchiveDetail();
  }

  function startArchiveSearch(filters) {
    resetArchiveSearch();
    const {query, scope} = archiveQuery(filters);
    const job = {filters: {...filters}, query, scope, cursor: 0, page: 0, batches: 0,
      records: [], gaps: 0, totalMatches: null, coverageIncomplete: false, mode: 'unknown', indexState: null,
      checked: false, hasMore: true, running: false, blocked: false,
      phase: 'idle', error: '', controller: null};
    archive.job = job;
    if (!query) {
      job.blocked = true;
      job.hasMore = false;
      job.phase = 'invalid-query';
      job.error = scope;
      renderUnifiedResults();
      return;
    }
    if (state.status && state.status.acervo && state.status.acervo.configured === false) {
      job.blocked = true;
      job.hasMore = false;
      job.phase = 'unavailable';
      job.error = 'A consulta ao acervo não está configurada no servidor.';
      renderUnifiedResults();
      return;
    }
    void runArchiveSearch(job);
  }

  function archiveCurrent(job, controller) {
    return archive.job === job && job.controller === controller && !controller.signal.aborted;
  }

  function getNome(record) {
    try {
      const data = typeof record.data_preview === 'string' ? JSON.parse(record.data_preview) : record.data_preview;
      if (!data || typeof data !== 'object') return 'Nome não informado';
      const texto = typeof data.texto === 'string' ? data.texto : '';
      const candidates = [texto.split('|')[1], texto.split(',')[1],
        data['NOME DO PROFISSIONAL'], data['NOME COMPLETO'], data.NOME,
        data.Nome, data.nome, data.nome_completo];
      return candidates.find(value => typeof value === 'string' && value.trim())?.trim() || 'Nome não informado';
    } catch (_error) { return 'Nome não informado'; }
  }

  // Reutiliza o mesmo padrão visual dos resultados de pessoas.
  // Não expande os campos de data_preview nem cria uma segunda lista.
  function archiveRow(record, job) {
    const card = node('article', 'person-card archive-result-row');
    const avatar = node('div', 'person-avatar', 'AC');
    avatar.setAttribute('aria-hidden', 'true');
    const identity = node('div', 'person-identity');
    identity.append(node('h3', 'person-name', 'Nome: ' + getNome(record)),
      node('p', 'person-document', 'Acervo · Fonte ' + String(record.source_id ?? record.source?.id ?? '—')));
    const kind = fact('Tipo', record.type || 'Registro', record.table || '', 'person-phone');
    const origin = fact('Origem', String(record.source?.path || record.table || 'Fonte do acervo').slice(0, 160), '', 'person-address');
    const details = node('button', 'details-button', 'Ver detalhes');
    details.type = 'button';
    details.setAttribute('aria-label', 'Ver detalhes do registro ' + archiveCount(record.id) + ' do acervo');
    details.addEventListener('click', () => {
      if (archive.job === job && state.signedIn) showArchiveRecord(record, job.query);
    });
    card.append(avatar, identity, kind, origin, details);
    return card;
  }

  // Uma linha discreta, dentro de results-list, para avançar o cursor do acervo.
  function archiveControlRow(job) {
    const warnings = [];
    if (job.error) warnings.push(job.error);
    if (job.gaps) warnings.push('Alguns intervalos não puderam ser lidos; resultados possivelmente incompletos.');
    if (['building', 'partial'].includes(job.indexState)) warnings.push('Índice parcial.');
    const partialFilters = Object.keys(job.filters).length > 1;
    if (partialFilters && job.query) warnings.push('O acervo usa um termo textual; os demais filtros são exclusivos da base de pessoas.');
    const canContinue = job.query && job.hasMore && !job.blocked;
    if (!job.running && !canContinue && !warnings.length) return null;
    const row = node('div', 'result-context archive-result-controls');
    row.style.gridColumn = '1 / -1';
    const status = node('span', '', job.running ? 'Pesquisando no acervo…' :
      job.batches ? 'Acervo · lote ' + archiveCount(job.page + 1) + ' · ' + archiveCount(job.records.length) + ' registros.' : 'Acervo.');
    status.setAttribute('role', 'status');
    row.append(status);
    if (warnings.length) row.append(node('span', 'result-context', ' ' + warnings.join(' ')));
    if (canContinue && !job.running) {
      const next = node('button', 'text-button', job.phase === 'error' ? 'Tentar novamente' : 'Mais resultados do acervo');
      next.type = 'button';
      next.addEventListener('click', () => { if (archive.job === job) void runArchiveSearch(job); });
      row.append(next);
    }
    return row;
  }

  function renderUnifiedResults() {
    const fragment = document.createDocumentFragment();
    const people = state.peopleLoading ? [] : state.people;
    people.forEach(person => fragment.append(personCard(person)));
    const job = archive.job;
    const records = job ? job.records : [];
    if (job) records.forEach(record => fragment.append(archiveRow(record, job)));
    const controls = job ? archiveControlRow(job) : null;
    if (controls) fragment.append(controls);
    const hasRows = Boolean(people.length || records.length || controls);
    $('results-list').replaceChildren(fragment);
    $('results-list').hidden = !hasRows;
    const searched = state.peopleSearched || Boolean(job);
    $('results-toolbar').hidden = !searched;
    $('results-title').textContent = 'Resultados da pesquisa';
    const first = state.page * 25 + 1;
    const last = first + people.length - 1;
    const peopleSummary = state.peopleLoading ? 'Pessoas: buscando…' : state.peopleFailed ? 'Pessoas: consulta interrompida' :
      people.length ? 'Pessoas: ' + numberFormat.format(first) + '–' + numberFormat.format(last) : 'Pessoas: 0';
    const archiveSummary = job ? ' · Acervo: ' + (job.running ? 'buscando…' :
      job.phase === 'invalid-query' || job.phase === 'unavailable' ? 'não consultado' :
      job.phase === 'error' ? 'consulta interrompida' : archiveCount(records.length) + ' registro(s) neste lote') : '';
    $('results-summary').textContent = peopleSummary + archiveSummary;
    $('empty-state').hidden = !searched || state.peopleLoading || state.peopleFailed || hasRows;
    $('pagination').hidden = state.peopleLoading || !(state.people.length || state.next || state.page > 0);
    $('export-button').disabled = !canExportResults();
  }

  function archiveBlock(job, message) {
    job.blocked = true;
    const error = new Error(message);
    throw error;
  }

  function hiddenArchiveRecord(record) {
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
  function archiveRecordCard(record, query) {
    const card = node('article', 'archive-record');
    const heading = node('div', 'archive-record-heading');
    heading.append(node('h3', '', 'Registro ' + archiveCount(record.id)), node('span', 'source-format', record.type || 'registro'));
    card.append(heading, node('p', 'archive-record-context', 'Fonte ' + record.source_id + ' · Ordem ' + archiveCount(record.ordinal) +
      (record.table ? ' · ' + record.table : '')));
    const raw = typeof record.data_preview === 'string' ? record.data_preview.slice(0, 8192) : '';
    if (!raw) card.append(node('p', 'binary-record', record.binary_bytes ? 'Conteúdo binário · ' + archiveCount(record.binary_bytes) + ' bytes. A prévia não abre anexos.' : 'Sem conteúdo textual neste registro.'));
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
    const source = record.source;
    if (source && source.id != null) {
      const origin = node('div', 'global-record-source');
      origin.append(node('p', '', 'Fonte ' + source.id + ' · ' + (source.path || 'Arquivo de origem')));
      card.append(origin);
    }
    return card;
  }
  function showArchiveRecord(record, query) {
    if (!state.signedIn) return;
    if (state.detailController) state.detailController.abort();
    state.detailController = null;
    archive.detailOpen = true;
    const title = node('h2', '', 'Registro ' + archiveCount(record.id) + ' do acervo');
    title.id = 'person-title';
    // O conteúdo expandido é montado somente ao clicar em Ver detalhes.
    $('person-content').replaceChildren(title, archiveRecordCard(record, query));
    openDialog('person-dialog');
  }

  async function runArchiveSearch(job) {
    if (archive.job !== job || job.running || !job.hasMore || job.blocked || !job.query) return;
    const controller = new AbortController();
    job.controller = controller;
    job.running = true;
    job.phase = 'running';
    job.error = '';
    renderUnifiedResults();
    try {
      if (!job.checked) {
        const statusResponse = await call('fontes.status', {}, {signal: controller.signal});
        const status = await statusResponse.json();
        if (!archiveCurrent(job, controller)) return;
        if (status.state !== 'available') throw new Error('O acervo está indisponível no momento.');
        const indexed = Object.prototype.hasOwnProperty.call(status, 'search_index');
        job.mode = indexed ? 'indexed' : 'scan';
        job.indexState = indexed && status.search_index ? status.search_index.state : null;
        if (indexed && !ARCHIVE_INDEX_STATES.has(job.indexState)) {
          archiveBlock(job, 'O índice do acervo não está disponível. Prepare o índice no servidor e inicie uma nova pesquisa.');
        }
        job.checked = true;
      }
      const after = job.cursor;
      // Apenas uma chamada de busca por lote. Sem while, sem leitura automática dos próximos IDs.
      const response = await call('fontes.buscar', {q: job.query, after_id: after, limit: ARCHIVE_PAGE_SIZE}, {signal: controller.signal});
      const result = await response.json();
      if (!archiveCurrent(job, controller)) return;
      if (job.mode === 'indexed' && result.mode !== 'indexed') {
        archiveBlock(job, 'A resposta não corresponde à busca indexada configurada. A leitura completa não será iniciada.');
      }
      if (result.mode === 'indexed') {
        job.mode = 'indexed';
        job.indexState = result.index && result.index.state;
        if (!ARCHIVE_INDEX_STATES.has(job.indexState)) archiveBlock(job, 'O índice do acervo não está disponível. Prepare o índice e inicie uma nova pesquisa.');
      } else job.mode = 'scan';
      const next = result.has_more ? archiveInteger(result.next_after_id) : null;
      const position = archiveInteger(result.cursor_position);
      const upper = archiveInteger(result.upper_id);
      const fetched = Array.isArray(result.records) ? result.records : [];
      if ((result.has_more && (next === null || next <= after || next !== position)) ||
          position === null || position < after || upper === null || position > upper ||
          fetched.length > ARCHIVE_PAGE_SIZE || result.query !== job.query) {
        archiveBlock(job, 'O servidor retornou um cursor inválido. Inicie uma nova pesquisa.');
      }
      setSignedIn(true);
      const seen = new Set();
      const records = [];
      for (const record of fetched) {
        if (hiddenArchiveRecord(record) || seen.has(record.id)) continue;
        seen.add(record.id);
        records.push(record);
      }
      // Substitui o lote anterior. O DOM e a memória não acumulam todos os resultados.
      closeArchiveDetail();
      job.records = records;
      job.page = job.batches;
      job.batches += 1;
      job.gaps += Array.isArray(result.skipped_ranges) ? result.skipped_ranges.length : 0;
      job.coverageIncomplete = job.coverageIncomplete || job.gaps > 0 ||
        ['building', 'partial'].includes(job.indexState) ||
        Boolean(result.scan_limited && !result.has_more);
      // Sem paginação extra. Uma resposta final no primeiro lote também
      // permite conhecer a quantidade exata de linhas exportáveis exibidas.
      const exact = exactSearchCount(result, records.length);
      if (job.coverageIncomplete) job.totalMatches = null;
      else if (job.batches === 1 && result.has_more === false) job.totalMatches = records.length;
      else if (exact !== null) job.totalMatches = exact;
      job.cursor = result.has_more ? next : position;
      job.hasMore = Boolean(result.has_more);
      job.phase = job.hasMore ? 'batch' : 'complete';
    } catch (error) {
      if (!archiveCurrent(job, controller) || error.name === 'AbortError') return;
      if (error.status === 401) {
        requireSearchLogin(job.filters);
        return;
      }
      job.phase = 'error';
      job.error = error.message || 'Não foi possível consultar o acervo. Tente novamente.';
    } finally {
      if (archiveCurrent(job, controller)) {
        job.controller = null;
        job.running = false;
        renderUnifiedResults();
      }
    }
  }

  function clearPeopleResults() {
    state.filters = null;
    state.people = [];
    state.peopleSearched = false;
    state.peopleFailed = false;
    state.peopleHasMore = null;
    state.peopleTotalMatches = null;
    state.page = 0;
    state.next = null;
    state.history = [null];
    $('results-list').replaceChildren();
    $('active-filters').replaceChildren();
    $('active-filters').hidden = true;
    $('results-toolbar').hidden = true;
    $('empty-state').hidden = true;
    $('previous-button').disabled = true;
    $('next-button').disabled = true;
  }

  function requireSearchLogin(filters) {
    // Qualquer 401 cancela ambas as buscas; apenas uma intenção é retomada após login.
    const retry = {...filters};
    state.generation += 1;
    if (state.controller) state.controller.abort();
    state.controller = null;
    resetArchiveSearch();
    clearPeopleResults();
    setLoading(false);
    $('export-button').disabled = true;
    requireLogin(() => search(retry));
  }

  function renderServiceStatus() {
    const status = serviceStatus[serviceStatus.active];
    $('service-label').textContent = status.label;
    $('service-state').className = 'service-state' + (status.kind ? ' ' + status.kind : '');
  }

  function setServiceStatus(view, label, kind = '') {
    if (view !== 'people' && view !== 'acervo') return;
    serviceStatus[view] = {label, kind};
    if (serviceStatus.active === view) renderServiceStatus();
  }

  function setActiveView(view) {
    if (view !== 'people' && view !== 'acervo') return;
    serviceStatus.active = view;
    renderServiceStatus();
  }

  function updatePeopleStatus(status) {
    if (status.state === 'ready') {
      const count = Number(status.indexed_documents);
      setServiceStatus('people', 'Base disponível' + (Number.isFinite(count) && count > 0 ? ' · ' + numberFormat.format(count) + ' documentos' : ''), 'ready');
      return;
    }
    const labels = {missing: 'Índice de pessoas não encontrado', disabled: 'Pesquisa de pessoas não configurada',
      indexing: 'Preparando índice de pessoas', preparing: 'Preparando índice de pessoas', stale: 'Índice de pessoas precisa ser atualizado'};
    const pending = ['disabled', 'indexing', 'preparing'].includes(status.state);
    setServiceStatus('people', labels[status.state] || 'Pesquisa de pessoas indisponível', pending ? '' : 'unavailable');
  }

  function node(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined && text !== null) element.textContent = String(text);
    return element;
  }

  function showNotice(message) {
    $('notice').textContent = message || '';
    $('notice').hidden = !message;
    if (message) $('live-status').textContent = message;
  }

  function setSignedIn(value) {
    const changed = state.signedIn !== value;
    if (changed) sessionRevision += 1;
    state.signedIn = value;
    $('session-label').textContent = value ? 'Sair' : 'Entrar';
    $('session-button').setAttribute('aria-label', value ? 'Sair do Acervo' : 'Entrar no Acervo');
    if (changed && !value) {
      if (state.status) state.status = {...state.status, exportacao_unificada: null};
      state.generation += 1;
      if (state.controller) state.controller.abort();
      state.controller = null;
      if (state.detailController) state.detailController.abort();
      state.detailController = null;
      if (state.exportController) state.exportController.abort();
      resetArchiveSearch();
      closeDialog('person-dialog');
      closeDialog('export-dialog');
      $('person-content').replaceChildren();
      clearPeopleResults();
      setLoading(false);
    }
    if (changed) extensionListeners.session.forEach((listener) => listener(value));
  }

  function focusPrimaryInput() {
    const archiveActive = $('people-view') && $('people-view').hidden;
    const target = archiveActive ? (state.signedIn ? 'acervo-source-query' : 'acervo-login-button') : 'query';
    $(target).focus();
  }

  function closeDialog(id) {
    if ($(id).open) $(id).close();
  }

  function openDialog(id) {
    if (!$(id).open) $(id).showModal();
  }

  function requireLogin(pending) {
    setSignedIn(false);
    state.pending = pending || null;
    $('login-error').hidden = true;
    $('access-key').value = '';
    openDialog('login-dialog');
    $('access-key').focus();
  }

  function readFilters() {
    const result = {};
    const query = $('query').value.trim();
    if (query) result.q = query;
    for (const field of fields) {
      const value = $('filter-' + field).value.trim();
      if (value) result[field] = value;
    }
    return result;
  }

  function validateFilters(filters) {
    if (!Object.keys(filters).length) return 'Digite um nome, documento, telefone ou endereço para começar.';
    for (const [field, value] of Object.entries(filters)) {
      if (['documento', 'telefone', 'cep'].includes(field) && value.replace(/\D/g, '').length < 3) return labels[field] + ': informe pelo menos três números.';
      if (field !== 'uf' && !['documento', 'telefone', 'cep'].includes(field) && value.length < 2) return labels[field] + ': informe pelo menos dois caracteres.';
      if (field === 'q' && /^[\d\s().+/-]+$/.test(value) && value.replace(/\D/g, '').length < 3) return 'Informe pelo menos três números para pesquisar um documento, telefone ou CEP.';
    }
    return null;
  }

  function updateFilterCount() {
    const count = fields.filter((field) => $('filter-' + field).value.trim()).length;
    $('filter-count').textContent = String(count);
    $('filter-count').hidden = !count;
    $('clear-button').hidden = !$('query').value.trim() && !count && !state.filters;
  }

  function toggleFilters(open) {
    const expanded = open === undefined ? $('filter-panel').hidden : Boolean(open);
    $('filter-panel').hidden = !expanded;
    $('filter-toggle').setAttribute('aria-expanded', String(expanded));
  }

  function renderFilterChips(filters) {
    const fragment = document.createDocumentFragment();
    for (const [key, value] of Object.entries(filters)) {
      const chip = node('span', 'filter-chip');
      chip.append(node('span', '', labels[key] + ': ' + value));
      const remove = node('button', '', '×');
      remove.type = 'button';
      remove.setAttribute('aria-label', 'Remover filtro ' + labels[key]);
      remove.addEventListener('click', () => {
        const nextFilters = {...state.filters};
        delete nextFilters[key];
        if (key === 'q') $('query').value = '';
        else $('filter-' + key).value = '';
        updateFilterCount();
        if (Object.keys(nextFilters).length) search(nextFilters);
        else resetSearch();
      });
      chip.append(remove);
      fragment.append(chip);
    }
    $('active-filters').replaceChildren(fragment);
    $('active-filters').hidden = !Object.keys(filters).length;
  }

  function setLoading(loading) {
    state.peopleLoading = loading;
    $('search-button').disabled = loading;
    $('search-button').querySelector('.button-spinner').hidden = !loading;
    $('loading-state').hidden = !loading;
    $('search-form').setAttribute('aria-busy', String(loading));
    if (loading) $('live-status').textContent = 'Pesquisando…';
    // Uma API lenta não oculta os resultados que já chegaram da outra.
    renderUnifiedResults();
  }

  function formatDocument(value) {
    const raw = String(value || '');
    if (/^\d{11}$/.test(raw)) return raw.replace(/(\d{3})(\d{3})(\d{3})(\d{2})/, '$1.$2.$3-$4');
    if (/^\d{14}$/.test(raw)) return raw.replace(/(\d{2})(\d{3})(\d{3})(\d{4})(\d{2})/, '$1.$2.$3/$4-$5');
    return raw || 'Documento não informado';
  }

  function phoneText(phone) {
    const ddd = String(phone.ddd || '');
    const raw = String(phone.telefone || '');
    const formatted = /^\d{8,9}$/.test(raw) ? raw.slice(0, -4) + '-' + raw.slice(-4) : raw;
    return [ddd ? '(' + ddd + ')' : '', formatted].filter(Boolean).join(' ') || 'Telefone não informado';
  }

  function addressText(address) {
    return String(address.endereco || '').trim() || 'Endereço não informado';
  }

  function locality(address) {
    return [address.bairro, [address.cidade, address.uf].filter(Boolean).join(' / ')].filter(Boolean).join(' · ');
  }

  function initials(name) {
    const parts = String(name || '').trim().split(/\s+/).filter(Boolean);
    return parts.length ? ((parts[0][0] || '') + (parts.length > 1 ? parts[parts.length - 1][0] : '')).toLocaleUpperCase('pt-BR') : '—';
  }

  function rows(person, key) {
    return Array.isArray(person[key]) ? person[key] : [];
  }

  function rowCount(person, key) {
    const count = Number(person.counts && person.counts[key]);
    return Number.isFinite(count) && count >= 0 ? count : rows(person, key).length;
  }

  function personName(person) {
    return String(person.nome || '').trim() || 'Nome não informado';
  }

  function fact(label, value, more, className) {
    const element = node('div', 'person-fact ' + className);
    element.append(node('p', 'fact-label', label), node('p', 'fact-value', value));
    if (more) element.append(node('span', 'fact-more', more));
    return element;
  }

  function personCard(person) {
    const card = node('article', 'person-card');
    const name = personName(person);
    const avatar = node('div', 'person-avatar', initials(person.nome));
    avatar.setAttribute('aria-hidden', 'true');
    const identity = node('div', 'person-identity');
    identity.append(node('h3', 'person-name', name), node('p', 'person-document', formatDocument(person.documento)));
    const phones = rows(person, 'telefones');
    const addresses = rows(person, 'enderecos');
    const phoneCount = rowCount(person, 'telefones');
    const addressCount = rowCount(person, 'enderecos');
    const phoneFact = fact('Telefone', phones.length ? phoneText(phones[0]) : 'Não informado', phoneCount > 1 ? '+' + numberFormat.format(phoneCount - 1) + ' disponível(is)' : '', 'person-phone');
    const addressFact = fact('Localização', addresses.length ? addressText(addresses[0]) : 'Não informada', addresses.length ? locality(addresses[0]) : '', 'person-address');
    if (addressCount > 1) addressFact.append(node('span', 'result-context', '+' + numberFormat.format(addressCount - 1) + ' endereço(s)'));
    const details = node('button', 'details-button', 'Ver detalhes');
    details.type = 'button';
    details.setAttribute('aria-label', 'Ver detalhes de ' + name);
    details.addEventListener('click', () => showPerson(person.documento));
    card.append(avatar, identity, phoneFact, addressFact, details);
    return card;
  }

  async function search(filters, cursor = null, page = 0, includeArchive = true) {
    const invalid = validateFilters(filters);
    if (invalid) { showNotice(invalid); return; }
    if (state.exportController) state.exportController.abort();
    if ($('export-dialog').open) closeDialog('export-dialog');
    const generation = ++state.generation;
    if (state.controller) state.controller.abort();
    const controller = new AbortController();
    state.controller = controller;
    showNotice('');
    if (includeArchive) {
      resetArchiveSearch();
      clearPeopleResults();
    }
    state.peopleSearched = true;
    state.peopleFailed = false;
    state.filters = {...filters};
    renderFilterChips(filters);
    updateFilterCount();
    setLoading(true);
    // A busca de pessoas e o primeiro lote do acervo começam independentemente.
    if (includeArchive) startArchiveSearch(filters);
    try {
      const response = await call('pessoas.buscar', {filters, limit: 25, cursor}, {signal: controller.signal});
      const result = await response.json();
      if (generation !== state.generation || controller.signal.aborted) return;
      setSignedIn(true);
      state.people = Array.isArray(result.people) ? result.people : [];
      state.peopleHasMore = result.has_more === false ? false : result.has_more === true ? true : null;
      const exact = exactSearchCount(result, state.people.length);
      if (page === 0 && state.peopleHasMore === false && Array.isArray(result.people)) {
        state.peopleTotalMatches = state.people.length;
      } else if (exact !== null) state.peopleTotalMatches = exact;
      state.next = result.has_more ? result.next_cursor || null : null;
      state.page = page;
      if (page === 0) state.history = [null];
      else state.history[page] = cursor;
      $('page-label').textContent = 'Página ' + numberFormat.format(page + 1);
      $('previous-button').disabled = page === 0;
      $('next-button').disabled = !state.next;
      $('live-status').textContent = state.people.length ? state.people.length + ' pessoa(s) nesta página.' : 'Nenhuma pessoa encontrada na base de pessoas.';
    } catch (error) {
      if (error.name === 'AbortError' || generation !== state.generation) return;
      if (error.status === 401) requireSearchLogin(filters);
      else {
        state.peopleFailed = true;
        state.peopleHasMore = null;
        state.peopleTotalMatches = null;
        state.people = [];
        state.next = null;
        showNotice(error.message || 'Não foi possível pesquisar. Confira sua conexão.');
      }
    } finally {
      if (generation === state.generation) {
        state.controller = null;
        setLoading(false);
      }
    }
  }

  function resetSearch() {
    if (state.exportController) state.exportController.abort();
    if ($('export-dialog').open) closeDialog('export-dialog');
    resetArchiveSearch();
    state.generation += 1;
    if (state.controller) state.controller.abort();
    state.controller = null;
    state.filters = null;
    state.people = [];
    state.peopleSearched = false;
    state.peopleFailed = false;
    state.peopleHasMore = null;
    state.peopleTotalMatches = null;
    state.page = 0;
    state.next = null;
    state.history = [null];
    $('search-form').reset();
    $('results-list').replaceChildren();
    $('active-filters').replaceChildren();
    $('active-filters').hidden = true;
    $('results-toolbar').hidden = true;
    $('empty-state').hidden = true;
    $('previous-button').disabled = true;
    $('next-button').disabled = true;
    showNotice('');
    setLoading(false);
    updateFilterCount();
    focusPrimaryInput();
  }

  const fieldLabels = {tipo_pessoa: 'Tipo de pessoa', documento: 'Documento', ddd: 'DDD', telefone: 'Telefone', fone_nota: 'Nota do telefone', classificacao: 'Classificação', dtatualizacao: 'Atualização na fonte', bloqueio: 'Bloqueio na fonte', blacklist: 'Sinalização na fonte', cpfvalido: 'Validação na fonte', whatsapp: 'WhatsApp na fonte', cep: 'CEP', uf: 'Estado', cidade: 'Cidade', bairro: 'Bairro', endereco: 'Endereço', latitude: 'Latitude', longitude: 'Longitude', valor: 'Valor informado', municipio: 'Município', nome: 'Nome', arquivo_origem: 'Arquivo de origem'};
  const skippedDetailFields = new Set(['id', 'hash', 'source_id', 'source_hash', 'auxilio_id', 'telefone_id', 'endereco_id', 'fonte_id', 'auxilio_fonte_id', 'dados_original', 'auxilio_dados_original', 'tabela_origem', 'auxilio_tabela_origem']);

  function detailValue(value) {
    if (value === null || value === undefined || value === '') return 'Não informado';
    if (typeof value === 'object') return JSON.stringify(value);
    return String(value);
  }

  function fieldLabel(key) {
    const raw = key.replace(/^(auxilio|telefone|endereco)_/, '');
    if (fieldLabels[raw]) return fieldLabels[raw];
    if (/^campo\d+$/.test(raw)) return 'Campo ' + Number(raw.slice(5)) + ' da fonte';
    const words = raw.replace(/_/g, ' ');
    return words.charAt(0).toLocaleUpperCase('pt-BR') + words.slice(1);
  }

  function detailSection(person, key, title) {
    const section = node('section', 'detail-section');
    const records = rows(person, key);
    const count = rowCount(person, key);
    const heading = node('h3', '', title);
    heading.append(node('span', 'detail-count', numberFormat.format(count)));
    section.append(heading);
    if (!records.length) {
      section.append(node('p', 'detail-section-empty', 'Sem informações disponíveis nesta fonte.'));
      return section;
    }
    records.forEach((record, index) => {
      const entry = node('article', 'detail-entry');
      let entryTitle = title === 'Telefones' ? phoneText(record) : title === 'Endereços' ? addressText(record) : 'Registro de auxílio ' + (index + 1);
      entry.append(node('h4', 'detail-entry-title', entryTitle));
      const list = node('dl', 'detail-fields');
      Object.entries(record).forEach(([field, value]) => {
        if (skippedDetailFields.has(field)) return;
        const item = node('div', 'detail-field');
        item.append(node('dt', '', fieldLabel(field)), node('dd', '', detailValue(value)));
        list.append(item);
      });
      entry.append(list);
      section.append(entry);
    });
    if (count > records.length) section.append(node('p', 'export-scope', 'Exibindo ' + numberFormat.format(records.length) + ' de ' + numberFormat.format(count) + ' registros disponíveis.'));
    return section;
  }

  function renderPerson(person) {
    const fragment = document.createDocumentFragment();
    const overview = node('div', 'person-overview');
    const avatar = node('div', 'person-avatar', initials(person.nome));
    avatar.setAttribute('aria-hidden', 'true');
    const identity = node('div', '');
    const title = node('h2', '', personName(person));
    title.id = 'person-title';
    identity.append(title, node('p', 'person-document', formatDocument(person.documento)));
    overview.append(avatar, identity);
    fragment.append(overview, detailSection(person, 'telefones', 'Telefones'), detailSection(person, 'enderecos', 'Endereços'), detailSection(person, 'auxilios', 'Auxílios'));
    if (person.truncated) fragment.append(node('p', 'notice', 'Há mais registros disponíveis do que os exibidos nesta visualização.'));
    fragment.append(node('p', 'detail-note', 'Os registros podem ter datas diferentes. Sinalizações, como WhatsApp e bloqueio, refletem o que estava registrado na fonte; não confirmam a situação atual.'));
    $('person-content').replaceChildren(fragment);
  }

  async function showPerson(documento) {
    archive.detailOpen = false;
    if (state.detailController) state.detailController.abort();
    const controller = new AbortController();
    state.detailController = controller;
    const title = node('h2', 'progress-label', 'Carregando informações…');
    title.id = 'person-title';
    $('person-content').replaceChildren(title);
    openDialog('person-dialog');
    try {
      const response = await call('pessoas.detalhes', {documento}, {signal: controller.signal});
      const result = await response.json();
      if (state.detailController !== controller) return;
      setSignedIn(true);
      renderPerson(result.person || result);
    } catch (error) {
      if (error.name === 'AbortError' || state.detailController !== controller) return;
      if (error.status === 401) {
        closeDialog('person-dialog');
        requireLogin(() => showPerson(documento));
      } else {
        const errorTitle = node('h2', 'progress-label', 'Não foi possível abrir os detalhes.');
        errorTitle.id = 'person-title';
        $('person-content').replaceChildren(errorTitle, node('p', 'form-error', error.message || 'Confira sua conexão e tente novamente.'));
      }
    } finally {
      if (state.detailController === controller) state.detailController = null;
    }
  }

  // Exporta a lista já retornada pelas duas APIs, sem buscar outras páginas
  // e sem incluir campos brutos que não aparecem na lista.
  function canExportResults() {
    const job = archive.job;
    return Boolean(state.signedIn && state.filters && !state.peopleLoading &&
      !(job && job.running) && (state.people.length || (job && job.records.length)));
  }

  function unifiedExportRows() {
    const header = ['Base', 'Nome', 'Documento / Registro', 'Telefone', 'Localização', 'Contexto', 'Tipo', 'Origem'];
    const result = [header];
    for (const person of state.people) {
      const phones = rows(person, 'telefones');
      const addresses = rows(person, 'enderecos');
      const context = [];
      if (addresses.length && locality(addresses[0])) context.push(locality(addresses[0]));
      if (rowCount(person, 'telefones') > 1) context.push('+' + (rowCount(person, 'telefones') - 1) + ' telefone(s) disponível(is)');
      if (rowCount(person, 'enderecos') > 1) context.push('+' + (rowCount(person, 'enderecos') - 1) + ' endereço(s) disponível(is)');
      result.push(['Pessoas', personName(person), formatDocument(person.documento),
        phones.length ? phoneText(phones[0]) : 'Não informado',
        addresses.length ? addressText(addresses[0]) : 'Não informada',
        context.join(' · '), '', '']);
    }
    for (const record of (archive.job?.records || [])) {
      result.push(['Acervo', getNome(record), 'Registro ' + archiveCount(record.id), '', '',
        'Fonte ' + String(record.source_id ?? record.source?.id ?? '—'),
        String(record.type || 'Registro'),
        String(record.source?.path || record.table || 'Fonte do acervo').slice(0, 160)]);
    }
    return result;
  }

  // O servidor deve enviar em status.exportacao_unificada uma capacidade
  // por formato, calculada para a sessão autenticada, por exemplo:
  // {enabled: true, formats: {xlsx: {max_records: 10000, allow_all: false},
  //                           pdf:  {max_records: 500, allow_all: false}}}
  // O backend precisa revalidar filtros, permissão de exportação, escopo,
  // limites e auditoria no próprio endpoint; este status apenas orienta a UI.
  function serverExportCapability(format) {
    const capability = state.status?.exportacao_unificada;
    const config = capability?.formats?.[format];
    if (capability?.enabled !== true || !config || !state.signedIn) return null;
    const max = Number(config.max_records);
    if (!Number.isSafeInteger(max) || max < 1) return null;
    return {max, allowAll: config.allow_all === true};
  }

  // Substitui o select original por um campo numérico e uma opção de
  // exportação integral da pesquisa autorizada. Não exige mudanças no HTML.
  function ensureExportQuantityControls() {
    let quantity = $('export-limit');
    let all = $('export-all-results');
    if (quantity.tagName.toLowerCase() === 'select') {
      const input = node('input', quantity.className);
      input.id = quantity.id;
      input.name = quantity.name || 'export-limit';
      input.type = 'number';
      input.min = '1';
      input.step = '1';
      input.inputMode = 'numeric';
      input.placeholder = 'Digite a quantidade';
      input.setAttribute('aria-label', 'Quantidade de registros');
      input.setAttribute('aria-describedby', 'export-scope');
      input.style.width = '100%';
      quantity.replaceWith(input);
      quantity = input;
    }
    if (!all) {
      const label = node('label', 'export-all-choice');
      label.id = 'export-all-choice';
      label.htmlFor = 'export-all-results';
      // Sobrescreve apenas este controle: os estilos globais de input/label
      // não devem transformar o checkbox em um campo de largura integral.
      const styles = {'display':'flex', 'align-items':'center', 'justify-content':'flex-start',
        'gap':'10px', 'margin':'10px 0 0', 'padding':'10px 12px', 'width':'100%',
        'box-sizing':'border-box', 'border':'1px solid rgba(127,127,127,.25)',
        'border-radius':'9px', 'cursor':'pointer', 'text-align':'left'};
      Object.entries(styles).forEach(([key, value]) => label.style.setProperty(key, value, 'important'));
      all = node('input', '');
      all.id = 'export-all-results';
      all.type = 'checkbox';
      all.name = 'export-all-results';
      all.setAttribute('aria-describedby', 'export-scope export-base-totals');
      const checkboxStyles = {'appearance':'auto', '-webkit-appearance':'auto', 'display':'inline-block',
        'width':'17px', 'height':'17px', 'min-width':'17px', 'min-height':'17px',
        'max-width':'17px', 'max-height':'17px', 'flex':'0 0 17px', 'margin':'0',
        'padding':'0', 'box-shadow':'none', 'accent-color':'#4263eb', 'cursor':'pointer'};
      Object.entries(checkboxStyles).forEach(([key, value]) => all.style.setProperty(key, value, 'important'));
      const copy = node('span', '');
      copy.style.cssText = 'display:flex;flex-direction:column;gap:3px;min-width:0;line-height:1.35;text-align:left;';
      const heading = node('span', '', 'Todos os resultados da pesquisa');
      heading.style.cssText = 'font-size:13px;font-weight:600;';
      const subtitle = node('span', '', '100% das correspondências autorizadas');
      subtitle.style.cssText = 'font-size:11px;font-weight:400;opacity:.7;';
      copy.append(heading, subtitle);
      label.append(all, copy);
      const anchor = quantity.closest('label') || quantity;
      anchor.insertAdjacentElement('afterend', label);
      const totals = node('div', '');
      totals.id = 'export-base-totals';
      totals.setAttribute('aria-live', 'polite');
      totals.style.cssText = 'display:grid;gap:5px;box-sizing:border-box;width:100%;margin:10px 0 0;padding:12px;border:1px solid rgba(127,127,127,.18);border-radius:9px;';
      const caption = node('span', '', 'Resultados da pesquisa atual');
      caption.id = 'export-search-total-caption';
      caption.style.cssText = 'font-size:12px;font-weight:500;opacity:.8;';
      const value = node('strong', '', '—');
      value.id = 'export-base-total-value';
      value.style.cssText = 'font-size:23px;line-height:1.15;font-weight:700;font-variant-numeric:tabular-nums;overflow-wrap:anywhere;';
      const breakdown = node('span', '', '');
      breakdown.id = 'export-base-total-breakdown';
      breakdown.style.cssText = 'font-size:12px;line-height:1.4;';
      const note = node('span', '', '');
      note.id = 'export-search-total-note';
      note.style.cssText = 'font-size:11px;line-height:1.4;opacity:.7;';
      totals.append(caption, value, breakdown, note);
      label.insertAdjacentElement('afterend', totals);
    }
    return {quantity, all};
  }

  function searchExportTotals() {
    const job = archive.job;
    const peopleLoaded = state.people.length;
    const archiveLoaded = job?.records.length || 0;
    const loaded = peopleLoaded + archiveLoaded;
    const peopleTotal = state.peopleSearched && !state.peopleLoading && !state.peopleFailed
      ? state.peopleTotalMatches : null;
    const archiveTotal = job && !job.running && !job.blocked && job.phase !== 'error' &&
      !job.coverageIncomplete ? job.totalMatches : null;
    const exact = peopleTotal !== null && archiveTotal !== null &&
      Number.isSafeInteger(peopleTotal + archiveTotal) ? peopleTotal + archiveTotal : null;
    const completeInMemory = exact !== null && exact === loaded && state.page === 0 &&
      state.peopleHasMore === false && job?.batches === 1 && job.hasMore === false;
    return {peopleLoaded, archiveLoaded, loaded, peopleTotal, archiveTotal, exact, completeInMemory};
  }

  function renderExportSearchTotals(totals) {
    const {peopleLoaded, archiveLoaded, loaded, peopleTotal, archiveTotal, exact} = totals;
    $('export-search-total-caption').textContent = exact === null
      ? 'Resultados carregados da pesquisa' : 'Total de resultados da pesquisa';
    $('export-base-total-value').textContent = numberFormat.format(exact === null ? loaded : exact);
    $('export-base-total-breakdown').textContent = 'Pessoas: ' + numberFormat.format(peopleTotal === null ? peopleLoaded : peopleTotal) +
      (peopleTotal === null ? ' carregadas' : '') + ' · Acervo: ' + numberFormat.format(archiveTotal === null ? archiveLoaded : archiveTotal) +
      (archiveTotal === null ? ' carregados' : '');
    $('export-search-total-note').textContent = exact === null
      ? 'Total exato da pesquisa ainda não informado pelas APIs. O número acima corresponde aos resultados carregados, não à base inteira.'
      : 'Contagem dos filtros ativos, somando pessoas e registros do acervo, sem deduplicação entre bases. ' +
        numberFormat.format(loaded) + ' registro(s) carregado(s) neste lote.';
  }

  function exportSettings() {
    const format = $('export-form').querySelector('input[name="export-format"]:checked')?.value === 'pdf' ? 'pdf' : 'xlsx';
    const totals = searchExportTotals();
    const {peopleLoaded: peopleCount, archiveLoaded: recordsCount, loaded: total} = totals;
    const partial = !totals.completeInMemory;
    const warning = Boolean(state.peopleFailed || archive.job?.phase === 'error' || archive.job?.blocked || archive.job?.gaps ||
      ['building', 'partial'].includes(archive.job?.indexState));
    const capability = serverExportCapability(format);
    const {quantity, all} = ensureExportQuantityControls();
    const raw = quantity.value.trim();
    const requested = /^\d+$/.test(raw) && Number.isSafeInteger(Number(raw)) && Number(raw) >= 1 ? Number(raw) : null;
    // Quando o usuário pede todos, não confundir a página exibida com o total
    // da pesquisa. Se todas as respostas já estiverem completas, exportar localmente.
    const remote = Boolean(capability) || (all.checked ? partial || warning : requested !== null && requested > total && (partial || warning));
    const limit = all.checked ? (remote ? null : total) : requested === null ? null :
      remote ? (totals.exact === null ? requested : Math.min(requested, totals.exact)) : Math.min(requested, total);
    const valid = all.checked ? (remote ? Boolean(capability?.allowAll) : total > 0) :
      requested !== null && (remote ? Boolean(capability && limit > 0 && limit <= capability.max) : limit > 0);
    let message;
    if (!all.checked && requested === null) {
      message = 'Digite uma quantidade inteira maior que zero.';
    } else if (remote && !capability) {
      message = 'O servidor ainda não disponibiliza a exportação completa das duas bases. ' +
        'É necessário implementar e autorizar resultados.exportar no backend. Nenhum download parcial será iniciado para esta opção.';
    } else if (remote && all.checked && !capability.allowAll) {
      message = 'A sua sessão não possui autorização para exportar todos os resultados neste formato.';
    } else if (remote && !all.checked && limit > capability.max) {
      message = 'O limite autorizado pelo servidor neste formato é ' + numberFormat.format(capability.max) + ' registro(s).';
    } else if (remote) {
      message = 'Exportação das duas bases no servidor: ' + (all.checked ? 'todos os resultados autorizados' : 'até ' + numberFormat.format(limit) + ' registro(s)') +
        ' correspondentes à pesquisa atual, desde o início. A quantidade final depende dos resultados disponíveis e das permissões da sessão.';
    } else {
      message = 'Exportação de ' + numberFormat.format(limit || 0) + ' registro(s) ' + (all.checked ? 'da pesquisa concluída' : 'do lote exibido, na ordem da lista') + '. ' +
        numberFormat.format(peopleCount) + ' pessoa(s) e ' + numberFormat.format(recordsCount) + ' registro(s) do acervo carregados.';
      if (!all.checked && requested > total) message += ' A pesquisa concluída contém menos registros que a quantidade solicitada.';
    }
    if (warning) message += ' Atenção: uma das consultas apresenta avisos de disponibilidade ou cobertura do índice.';
    $('export-scope').textContent = message;
    const busy = Boolean(state.exportController);
    quantity.disabled = busy || all.checked || !canExportResults();
    quantity.required = !all.checked;
    quantity.setAttribute('aria-invalid', String(!all.checked && !valid));
    all.disabled = busy || !canExportResults();
    const choice = $('export-all-choice');
    if (choice) {
      choice.style.setProperty('border-color', all.checked ? '#4263eb' : 'rgba(127,127,127,.25)', 'important');
      choice.style.setProperty('background', all.checked ? 'rgba(66,99,235,.06)' : 'transparent', 'important');
      choice.style.setProperty('cursor', all.disabled ? 'default' : 'pointer', 'important');
      choice.style.opacity = all.disabled ? '.65' : '1';
    }
    renderExportSearchTotals(totals);
    for (const input of $('export-form').querySelectorAll('input[name="export-format"]')) input.disabled = busy;
    $('export-submit').textContent = busy ? 'Preparando arquivo…' : 'Baixar ' + (format === 'pdf' ? 'PDF' : 'Excel');
    $('export-submit').disabled = busy || !valid || !canExportResults();
    return {format, total, limit, remote, valid};
  }

  function exportXml(value) {
    return String(value ?? '').replace(/[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]/g, '')
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&apos;');
  }

  // ZIP sem compressão: suficiente para os lotes pequenos exibidos no portal.
  // O XLSX é um pacote OOXML real, sem dependência de CDN ou bibliotecas extras.
  function exportZip(files) {
    const encode = new TextEncoder();
    const table = new Uint32Array(256);
    for (let i = 0; i < 256; i++) {
      let value = i;
      for (let bit = 0; bit < 8; bit++) value = (value & 1) ? 0xedb88320 ^ (value >>> 1) : value >>> 1;
      table[i] = value >>> 0;
    }
    const crc32 = bytes => {
      let crc = 0xffffffff;
      for (const byte of bytes) crc = table[(crc ^ byte) & 255] ^ (crc >>> 8);
      return (crc ^ 0xffffffff) >>> 0;
    };
    const chunks = [], central = [];
    let offset = 0, centralSize = 0;
    for (const [name, text] of Object.entries(files)) {
      const filename = encode.encode(name), content = encode.encode(text), crc = crc32(content);
      const local = new Uint8Array(30 + filename.length), lv = new DataView(local.buffer);
      lv.setUint32(0, 0x04034b50, true); lv.setUint16(4, 20, true); lv.setUint16(6, 0x800, true);
      lv.setUint16(12, 33, true); lv.setUint32(14, crc, true);
      lv.setUint32(18, content.length, true); lv.setUint32(22, content.length, true);
      lv.setUint16(26, filename.length, true); local.set(filename, 30);
      const entry = new Uint8Array(46 + filename.length), cv = new DataView(entry.buffer);
      cv.setUint32(0, 0x02014b50, true); cv.setUint16(4, 20, true); cv.setUint16(6, 20, true);
      cv.setUint16(8, 0x800, true); cv.setUint16(14, 33, true); cv.setUint32(16, crc, true);
      cv.setUint32(20, content.length, true); cv.setUint32(24, content.length, true);
      cv.setUint16(28, filename.length, true); cv.setUint32(42, offset, true); entry.set(filename, 46);
      chunks.push(local, content); central.push(entry);
      offset += local.length + content.length; centralSize += entry.length;
    }
    const end = new Uint8Array(22), ev = new DataView(end.buffer);
    ev.setUint32(0, 0x06054b50, true); ev.setUint16(8, central.length, true); ev.setUint16(10, central.length, true);
    ev.setUint32(12, centralSize, true); ev.setUint32(16, offset, true);
    return new Blob([...chunks, ...central, end], {type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'});
  }

  function exportXlsx(data) {
    const ns = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main';
    const rel = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships';
    const pkg = 'http://schemas.openxmlformats.org/package/2006/relationships';
    const xml = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>';
    const widths = [13, 34, 24, 21, 42, 42, 20, 48];
    const cells = data.map((row, i) => '<row r="' + (i + 1) + '">' + row.map((value, j) =>
      '<c r="' + String.fromCharCode(65 + j) + (i + 1) + '" t="inlineStr" s="' + (i ? 2 : 1) + '"><is><t xml:space="preserve">' +
      exportXml(value) + '</t></is></c>').join('') + '</row>').join('');
    return exportZip({
      '[Content_Types].xml': xml + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>',
      '_rels/.rels': xml + '<Relationships xmlns="' + pkg + '"><Relationship Id="rId1" Type="' + rel + '/officeDocument" Target="xl/workbook.xml"/></Relationships>',
      'xl/workbook.xml': xml + '<workbook xmlns="' + ns + '" xmlns:r="' + rel + '"><sheets><sheet name="Resultados" sheetId="1" r:id="rId1"/></sheets></workbook>',
      'xl/_rels/workbook.xml.rels': xml + '<Relationships xmlns="' + pkg + '"><Relationship Id="rId1" Type="' + rel + '/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="' + rel + '/styles" Target="styles.xml"/></Relationships>',
      'xl/styles.xml': xml + '<styleSheet xmlns="' + ns + '"><fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><color rgb="FFFFFFFF"/><sz val="11"/><name val="Calibri"/></font></fonts><fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF243B53"/><bgColor indexed="64"/></patternFill></fill></fills><borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="3"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf></cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>',
      'xl/worksheets/sheet1.xml': xml + '<worksheet xmlns="' + ns + '"><dimension ref="A1:H' + data.length + '"/><sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews><sheetFormatPr defaultRowHeight="18"/><cols>' + widths.map((width, i) => '<col min="' + (i+1) + '" max="' + (i+1) + '" width="' + width + '" customWidth="1"/>').join('') + '</cols><sheetData>' + cells + '</sheetData><autoFilter ref="A1:H' + data.length + '"/></worksheet>'
    });
  }

  // PDF textual real, com fontes padrão e suporte aos caracteres portugueses.
  function exportPdf(data) {
    const extra = '€\u0081‚ƒ„…†‡ˆ‰Š‹Œ\u008dŽ\u008f\u0090‘’“”•–—˜™š›œ\u009džŸ';
    const hex = value => Array.from(String(value ?? '')).map(char => {
      const code = char.codePointAt(0), pos = extra.indexOf(char);
      const byte = code >= 32 && code <= 126 || code >= 160 && code <= 255 ? code : pos >= 0 ? 128 + pos : 63;
      return byte.toString(16).padStart(2, '0');
    }).join('');
    const wrap = (value, size = 78) => {
      let remaining = String(value ?? '').replace(/\s+/g, ' ').trim();
      const lines = [];
      while (remaining.length > size) {
        let cut = remaining.lastIndexOf(' ', size);
        if (cut < 1) cut = size;
        lines.push(remaining.slice(0, cut)); remaining = remaining.slice(cut).trimStart();
      }
      if (remaining) lines.push(remaining);
      return lines;
    };
    const objects = ['', '', '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>', '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>'];
    const add = value => (objects.push(value), objects.length);
    const pages = [];
    let commands = [], y = 0, page = 0;
    const text = (value, x, at, size = 10, bold = false) => commands.push('BT /' + (bold ? 'F2' : 'F1') + ' ' + size + ' Tf 1 0 0 1 ' + x + ' ' + at + ' Tm <' + hex(value) + '> Tj ET');
    const start = () => {
      page += 1; commands = []; y = 521;
      text('Resultados da pesquisa', 38, 558, 18, true);
      text('Pessoas e acervo · ' + (data.length - 1) + ' registros exportados', 38, 540, 10);
      commands.push('0.75 G 38 532 m 804 532 l S 0 G');
    };
    const finish = () => {
      text('Página ' + page + ' · Registros selecionados da lista exibida', 38, 28, 9);
      const stream = commands.join('\n') + '\n';
      const contentId = add('<< /Length ' + stream.length + ' >>\nstream\n' + stream + 'endstream');
      pages.push(add('<< /Type /Page /Parent 2 0 R /MediaBox [0 0 842 595] /Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents ' + contentId + ' 0 R >>'));
    };
    start();
    data.slice(1).forEach((row, i) => {
      const lines = [{value: (i+1) + '. ' + row[0] + ' | ' + row[1], bold: true}];
      for (let j = 2; j < row.length; j++) {
        if (!row[j]) continue;
        for (const value of wrap(data[0][j] + ': ' + row[j])) lines.push({value, bold: false});
      }
      const expanded = lines.flatMap(line => wrap(line.value, 76).map(value => ({value, bold: line.bold})));
      if (y - (expanded.length * 14 + 10) < 48 && y < 521) { finish(); start(); }
      for (const line of expanded) {
        if (y < 48) { finish(); start(); }
        text(line.value, line.bold ? 38 : 48, y, 10, line.bold); y -= 14;
      }
      commands.push('0.88 G 38 ' + (y+3) + ' m 804 ' + (y+3) + ' l S 0 G'); y -= 10;
    });
    finish();
    objects[0] = '<< /Type /Catalog /Pages 2 0 R >>';
    objects[1] = '<< /Type /Pages /Count ' + pages.length + ' /Kids [' + pages.map(id => id + ' 0 R').join(' ') + '] >>';
    let file = '%PDF-1.4\n';
    const offsets = [0];
    objects.forEach((object, i) => { offsets.push(file.length); file += (i+1) + ' 0 obj\n' + object + '\nendobj\n'; });
    const xref = file.length;
    file += 'xref\n0 ' + offsets.length + '\n0000000000 65535 f \n' + offsets.slice(1).map(offset => String(offset).padStart(10, '0') + ' 00000 n \n').join('') +
      'trailer\n<< /Size ' + offsets.length + ' /Root 1 0 R >>\nstartxref\n' + xref + '\n%%EOF\n';
    return new Blob([file], {type: 'application/pdf'});
  }

  async function exportResults() {
    if (!canExportResults() || state.exportController) return;
    const settings = exportSettings();
    if (!settings.valid) return;
    const filters = {...state.filters};
    const generation = state.generation;
    const controller = new AbortController();
    state.exportController = controller;
    $('export-error').hidden = true;
    $('export-form').setAttribute('aria-busy', 'true');
    exportSettings();
    let url = null;
    try {
      let blob;
      let exportedCount = null;
      let filename = 'Resultados-unificados-' + new Date().toISOString().slice(0, 10) + '.' + settings.format;
      if (!settings.remote) {
        const data = unifiedExportRows().slice(0, settings.limit + 1);
        exportedCount = data.length - 1;
        if (exportedCount < 1) throw new Error('Nenhum registro disponível para exportação.');
        blob = settings.format === 'pdf' ? exportPdf(data) : exportXlsx(data);
      } else {
        // Contrato para um endpoint novo, que deve existir no backend.
        // Nunca usa a paginação de pessoas.buscar/fontes.buscar para contornar limites.
        const capability = serverExportCapability(settings.format);
        if (!capability || (settings.limit === null ? !capability.allowAll : settings.limit > capability.max)) {
          throw new Error('O servidor não autorizou esta quantidade de registros.');
        }
        const response = await call(EXPORT_ACTION, {
          format: settings.format,
          filters,
          archive_query: archiveQuery(filters).query,
          scope: 'search',
          limit: settings.limit
        }, {signal: controller.signal});
        if (response.ok === false) {
          const error = new Error('O servidor não conseguiu preparar a exportação (' + response.status + ').');
          error.status = response.status; throw error;
        }
        const type = (response.headers.get('Content-Type') || '').split(';')[0].trim().toLowerCase();
        const expected = settings.format === 'pdf' ? 'application/pdf' : 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet';
        if (type !== expected && type !== 'application/octet-stream') throw new Error('O servidor não retornou um arquivo no formato solicitado.');
        blob = await response.blob();
        if (blob.size === 0) throw new Error('O servidor retornou um arquivo vazio.');
        const signature = new Uint8Array(await blob.slice(0, 5).arrayBuffer());
        const isPdf = signature.length >= 5 && String.fromCharCode(...signature) === '%PDF-';
        const isZip = signature.length >= 4 && signature[0] === 0x50 && signature[1] === 0x4b && signature[2] === 3 && signature[3] === 4;
        if (settings.format === 'pdf' ? !isPdf : !isZip) throw new Error('O arquivo recebido não corresponde ao formato solicitado.');
        const disposition = response.headers.get('Content-Disposition') || '';
        const match = disposition.match(/filename="([^"\r\n]+)"/);
        if (match) {
          const clean = match[1].replace(/[\\/\x00-\x1f\x7f]/g, '').slice(0, 160);
          if (clean.toLowerCase().endsWith('.' + settings.format)) filename = clean;
        }
        const returned = response.headers.get('X-Exported-Records');
        if (returned !== null && /^\d+$/.test(returned) && Number.isSafeInteger(Number(returned))) exportedCount = Number(returned);
      }
      if (controller.signal.aborted || !state.signedIn || state.generation !== generation) return;
      url = URL.createObjectURL(blob);
      const link = node('a', '');
      link.href = url; link.download = filename;
      document.body.append(link);
      try { link.click(); } finally { link.remove(); }
      state.exportController = null;
      closeDialog('export-dialog');
      $('live-status').textContent = exportedCount === null ? 'Download do arquivo preparado pelo servidor iniciado.' :
        'Download iniciado: ' + numberFormat.format(exportedCount) + ' registro(s).';
    } catch (error) {
      if (controller.signal.aborted || error.name === 'AbortError') return;
      if (error.status === 401) {
        requireSearchLogin(filters);
        return;
      }
      $('export-error').textContent = error.status === 403 ? 'Você não tem permissão para esta exportação.' :
        error.message || 'Não foi possível preparar o arquivo. Tente novamente.';
      $('export-error').hidden = false;
    } finally {
      if (url) setTimeout(() => URL.revokeObjectURL(url), 5000);
      if (state.exportController === controller) state.exportController = null;
      if (!state.exportController) {
        $('export-form').setAttribute('aria-busy', 'false');
        exportSettings();
      }
    }
  }

  async function refreshExportCapability() {
    const revision = sessionRevision;
    try {
      const response = await call('status');
      const status = await response.json();
      if (revision !== sessionRevision || !state.signedIn || status.auth_required !== false) return;
      state.status = {...state.status, ...status, exportacao_unificada: status.exportacao_unificada || null};
      if ($('export-dialog').open) exportSettings();
    } catch (_error) { /* O modo local continua disponível. */ }
  }

  async function refreshStatus() {
    const revision = sessionRevision;
    try {
      const response = await call('status');
      const status = await response.json();
      if (revision !== sessionRevision) return;
      state.status = status;
      setSignedIn(status.auth_required === false);
      updatePeopleStatus(status);
      extensionListeners.status.forEach((listener) => listener(status));
      if (status.state === 'indexing') setTimeout(refreshStatus, 15000);
    } catch (error) {
      setServiceStatus('people', 'Não foi possível conectar à pesquisa de pessoas', 'unavailable');
    }
  }

  $('search-form').addEventListener('submit', (event) => { event.preventDefault(); search(readFilters()); });
  $('search-form').addEventListener('input', updateFilterCount);
  $('search-form').addEventListener('change', updateFilterCount);
  $('filter-toggle').addEventListener('click', () => toggleFilters());
  $('clear-button').addEventListener('click', resetSearch);
  $('adjust-filters').addEventListener('click', () => { toggleFilters(true); $('filter-documento').focus(); });
  $('pagination').setAttribute('aria-label', 'Paginação da base de pessoas');
  $('next-button').addEventListener('click', () => { if (state.next && state.filters) search({...state.filters}, state.next, state.page + 1, false); });
  $('previous-button').addEventListener('click', () => { if (state.page > 0 && state.filters) search({...state.filters}, state.history[state.page - 1], state.page - 1, false); });
  $('about-button').addEventListener('click', () => openDialog('about-dialog'));
  document.querySelectorAll('[data-close-dialog]').forEach((button) => button.addEventListener('click', () => closeDialog(button.dataset.closeDialog)));

  $('session-button').addEventListener('click', async () => {
    if (!state.signedIn) { requireLogin(); return; }
    $('session-button').disabled = true;
    try {
      await call('auth.sair');
      setSignedIn(false);
      state.pending = null;
      closeDialog('person-dialog');
      closeDialog('export-dialog');
      $('person-content').replaceChildren();
      resetSearch();
      $('live-status').textContent = 'Você saiu do Acervo.';
    } catch (error) { showNotice('Não foi possível encerrar o acesso. Tente novamente.'); }
    finally { $('session-button').disabled = false; }
  });

  $('login-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const key = $('access-key').value;
    if (!key) return;
    if (state.loginController) state.loginController.abort();
    const controller = new AbortController();
    state.loginController = controller;
    $('login-submit').disabled = true;
    $('login-submit').textContent = 'Entrando…';
    $('login-error').hidden = true;
    try {
      await call('auth.entrar', {api_key: key}, {signal: controller.signal});
      $('access-key').value = '';
      setSignedIn(true);
      const pending = state.pending;
      state.pending = null;
      state.loginController = null;
      closeDialog('login-dialog');
      if (pending) pending();
      else focusPrimaryInput();
      void refreshExportCapability();
    } catch (error) {
      if (error.name === 'AbortError') return;
      $('login-error').textContent = error.status === 401 || error.status === 403 ? 'Essa chave não foi reconhecida. Confira e tente novamente.' : error.message || 'Não foi possível entrar. Tente novamente.';
      $('login-error').hidden = false;
    } finally {
      if (state.loginController === controller) state.loginController = null;
      $('login-submit').disabled = false;
      $('login-submit').textContent = 'Entrar no Acervo';
    }
  });

  $('login-dialog').addEventListener('close', () => { $('access-key').value = ''; if (state.loginController) state.loginController.abort(); state.pending = null; });
  $('person-dialog').addEventListener('close', () => {
    if ($('person-dialog').open) return;
    if (state.detailController) state.detailController.abort();
    archive.detailOpen = false;
    $('person-content').replaceChildren();
  });
  $('export-dialog').addEventListener('close', () => { if (!$('export-dialog').open && state.exportController) state.exportController.abort(); });
  $('export-button').addEventListener('click', () => {
    if (!canExportResults()) return;
    $('export-error').hidden = true;
    const {quantity, all} = ensureExportQuantityControls();
    all.checked = true;
    quantity.value = String(Math.max(1, state.people.length + (archive.job?.records.length || 0)));
    exportSettings();
    openDialog('export-dialog');
    void refreshExportCapability();
  });
  $('export-form').addEventListener('input', exportSettings);
  $('export-form').addEventListener('change', exportSettings);
  $('export-form').addEventListener('submit', (event) => { event.preventDefault(); exportResults(); });

  const tip = $('search-tip');
  globalThis.LeitorPortal = {
    requireLogin, setActiveView, setServiceStatus,
    isSignedIn: () => state.signedIn,
    onStatus(listener) { extensionListeners.status.push(listener); if (state.status) listener(state.status); },
    onSession(listener) { extensionListeners.session.push(listener); },
  };
  tip.textContent = 'Use partes do nome ou abreviações: av, qd, cj, st.';
  refreshStatus();
})();
