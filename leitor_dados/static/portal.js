







(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const {call} = globalThis.LeitorAPI;
  const fields = ['documento', 'nome', 'telefone', 'cep', 'uf', 'cidade', 'bairro', 'endereco'];
  const labels = {q: 'Pesquisa', documento: 'Documento', nome: 'Nome', telefone: 'Telefone', cep: 'CEP', uf: 'Estado', cidade: 'Cidade', bairro: 'Bairro', endereco: 'Endereço'};
  const numberFormat = new Intl.NumberFormat('pt-BR');
  const extensionListeners = {session: [], status: []};
  const state = {filters: null, people: [], history: [null], page: 0, next: null, controller: null, generation: 0, signedIn: false, pending: null, status: null, exportController: null, detailController: null, loginController: null, peopleLoading: false, peopleSearched: false, peopleFailed: false};
  const serviceStatus = {active: 'people', people: {label: 'Verificando disponibilidade', kind: ''}, acervo: {label: 'Análise de fontes não configurada', kind: ''}};

  // Resultados das duas APIs na mesma lista. A segunda API lê um lote por vez.
  const ARCHIVE_PAGE_SIZE = 25;
  const ARCHIVE_INDEX_STATES = new Set(['building', 'ready', 'partial']);
  const archive = {job: null, detailOpen: false};

  function archiveCount(value) {
    return Number.isSafeInteger(value) && value >= 0 ? numberFormat.format(value) : '—';
  }

  function archiveInteger(value) {
    if (!/^\d{1,16}$/.test(String(value))) return null;
    const parsed = Number(value);
    return Number.isSafeInteger(parsed) && parsed >= 0 ? parsed : null;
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
      records: [], gaps: 0, mode: 'unknown', indexState: null,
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

  // Reutiliza o mesmo padrão visual dos resultados de pessoas.
  // Não expande os campos de data_preview nem cria uma segunda lista.
  function archiveRow(record, job) {
    const card = node('article', 'person-card archive-result-row');
    const avatar = node('div', 'person-avatar', 'AC');
    avatar.setAttribute('aria-hidden', 'true');
    const identity = node('div', 'person-identity');
    console.log('record', record);
    const texto = JSON.parse(record.data_preview).texto || '';

    const nome = texto.split('|')[1]?.trim()
    || texto.split(',')[1]?.trim()
    || 'Nome não informado';
    identity.append(node('h3', 'person-name', 'Nome: ' + nome),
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
    $('export-button').disabled = state.peopleLoading || !state.people.length;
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
      job.gaps = Array.isArray(result.skipped_ranges) ? result.skipped_ranges.length : 0;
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
    state.signedIn = value;
    $('session-label').textContent = value ? 'Sair' : 'Entrar';
    $('session-button').setAttribute('aria-label', value ? 'Sair do Acervo' : 'Entrar no Acervo');
    if (changed && !value) {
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
    resetArchiveSearch();
    state.generation += 1;
    if (state.controller) state.controller.abort();
    state.controller = null;
    state.filters = null;
    state.people = [];
    state.peopleSearched = false;
    state.peopleFailed = false;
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

  function exportSettings() {
    const format = $('export-form').querySelector('input[name="export-format"]:checked').value;
    const maximum = format === 'pdf' ? 500 : 10000;
    for (const option of $('export-limit').options) option.disabled = Number(option.value) > maximum;
    if (Number($('export-limit').value) > maximum) $('export-limit').value = String(maximum);
    const limit = Number($('export-limit').value);
    const recordLimit = format === 'pdf' ? 10 : 100;
    $('export-scope').textContent = 'Exportação exclusiva da base de pessoas. Até ' + numberFormat.format(limit) + ' pessoas do filtro aplicado, a partir do início do resultado. Por pessoa: até ' + recordLimit + ' telefones, ' + recordLimit + ' endereços e ' + recordLimit + ' auxílios. O arquivo pode conter mais de uma linha por pessoa.';
    $('export-submit').textContent = 'Baixar ' + (format === 'pdf' ? 'PDF' : 'Excel');
    return {format, limit};
  }

  async function exportResults() {
    if (!state.filters) return;
    const settings = exportSettings();
    if (state.exportController) state.exportController.abort();
    const controller = new AbortController();
    state.exportController = controller;
    $('export-error').hidden = true;
    $('export-submit').disabled = true;
    $('export-submit').textContent = 'Preparando arquivo…';
    $('export-form').setAttribute('aria-busy', 'true');
    try {
      const response = await call('pessoas.exportar', {...settings, filters: {...state.filters}}, {signal: controller.signal});
      const blob = await response.blob();
      if (controller.signal.aborted) return;
      const url = URL.createObjectURL(blob);
      const link = node('a', '');
      const disposition = response.headers.get('Content-Disposition') || '';
      const match = disposition.match(/filename="([^"\r\n]+)"/);
      const fallback = 'Acervo-' + new Date().toISOString().slice(0, 10) + '.' + settings.format;
      link.href = url;
      link.download = match ? match[1].replace(/[\\/\x00-\x1f\x7f]/g, '').slice(0, 180) : fallback;
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 5000);
      state.exportController = null;
      closeDialog('export-dialog');
      $('live-status').textContent = 'Arquivo preparado. O download foi iniciado.';
    } catch (error) {
      if (error.name === 'AbortError') return;
      if (error.status === 401) {
        closeDialog('export-dialog');
        requireLogin(() => openDialog('export-dialog'));
      } else {
        $('export-error').textContent = error.message || 'Não foi possível preparar o arquivo. Tente novamente.';
        $('export-error').hidden = false;
      }
    } finally {
      if (state.exportController === controller) state.exportController = null;
      $('export-submit').disabled = false;
      $('export-form').setAttribute('aria-busy', 'false');
      exportSettings();
    }
  }

  async function refreshStatus() {
    try {
      const response = await call('status');
      const status = await response.json();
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
  $('export-dialog').addEventListener('close', () => { if (state.exportController) state.exportController.abort(); });
  $('export-button').addEventListener('click', () => { if (!state.filters || !state.people.length) return; $('export-error').hidden = true; exportSettings(); openDialog('export-dialog'); });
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



