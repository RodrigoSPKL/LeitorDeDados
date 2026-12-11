(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const fields = ['documento', 'nome', 'telefone', 'cep', 'uf', 'cidade', 'bairro', 'endereco'];
  const labels = {q: 'Pesquisa', documento: 'Documento', nome: 'Nome', telefone: 'Telefone', cep: 'CEP', uf: 'Estado', cidade: 'Cidade', bairro: 'Bairro', endereco: 'Endereço'};
  const numberFormat = new Intl.NumberFormat('pt-BR');
  const extensionListeners = {session: [], status: []};
  const state = {filters: null, people: [], history: [null], page: 0, next: null, controller: null, generation: 0, signedIn: false, pending: null, status: null, exportController: null, detailController: null, loginController: null};
  const serviceStatus = {active: 'people', people: {label: 'Verificando disponibilidade', kind: ''}, acervo: {label: 'Análise de fontes não configurada', kind: ''}};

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

  async function request(path, options = {}) {
    let response;
    try {
      const webPath = path.startsWith('/api/portal/') ? '/web/portal/' + path.slice('/api/portal/'.length) : path;
      response = await fetch(webPath, {credentials: 'same-origin', cache: 'no-store', ...options});
    } catch (error) {
      if (error.name === 'AbortError') throw error;
      throw new Error('Não foi possível conectar ao Acervo. Confira sua conexão e tente novamente.');
    }
    if (!response.ok) {
      const messages = {400: 'Confira os campos da pesquisa e tente novamente.', 401: 'Entre para continuar a pesquisa.', 403: 'Seu acesso não permite realizar esta ação.', 404: 'Esta informação ainda não está disponível.', 409: 'A base está sendo preparada. Tente novamente em alguns instantes.', 413: 'Esse resultado é muito grande. Reduza a quantidade de pessoas ou refine os filtros.', 422: 'Confira os campos informados. Use pelo menos duas letras ou três números.', 429: 'Há muitas consultas em andamento. Aguarde um instante e tente novamente.', 503: 'A pesquisa está temporariamente indisponível. Tente novamente em instantes.', 504: 'Essa pesquisa demorou mais que o esperado. Acrescente um filtro para torná-la mais específica.'};
      const error = new Error(messages[response.status] || 'Não foi possível concluir a solicitação. Tente novamente.');
      error.status = response.status;
      throw error;
    }
    return response;
  }

  function post(path, payload, signal) {
    return request(path, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload), signal});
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
    $('search-button').disabled = loading;
    $('search-button').querySelector('.button-spinner').hidden = !loading;
    $('loading-state').hidden = !loading;
    $('results-list').hidden = loading;
    $('pagination').hidden = loading || !state.people.length;
    $('export-button').disabled = loading;
    $('search-form').setAttribute('aria-busy', String(loading));
    if (loading) {
      $('empty-state').hidden = true;
      $('live-status').textContent = 'Pesquisando. Aguarde um instante.';
    }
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

  async function search(filters, cursor = null, page = 0) {
    const invalid = validateFilters(filters);
    if (invalid) { showNotice(invalid); return; }
    const generation = ++state.generation;
    if (state.controller) state.controller.abort();
    const controller = new AbortController();
    state.controller = controller;
    showNotice('');
    setLoading(true);
    try {
      const response = await post('/api/portal/search', {filters, limit: 25, cursor}, controller.signal);
      const result = await response.json();
      if (generation !== state.generation) return;
      setSignedIn(true);
      state.filters = {...filters};
      state.people = Array.isArray(result.people) ? result.people : [];
      state.next = result.next_cursor || null;
      state.page = page;
      if (page === 0) state.history = [null];
      else state.history[page] = cursor;
      const fragment = document.createDocumentFragment();
      state.people.forEach((person) => fragment.append(personCard(person)));
      $('results-list').replaceChildren(fragment);
      $('results-toolbar').hidden = false;
      $('empty-state').hidden = state.people.length !== 0;
      const first = page * 25 + 1;
      const last = first + state.people.length - 1;
      $('results-summary').textContent = state.people.length ? 'Exibindo ' + numberFormat.format(first) + '–' + numberFormat.format(last) + ' · Agrupado por documento' : 'Nenhuma pessoa corresponde a esta pesquisa.';
      $('results-title').textContent = state.people.length === 1 ? 'Pessoa encontrada' : 'Pessoas encontradas';
      $('page-label').textContent = 'Página ' + numberFormat.format(page + 1);
      $('previous-button').disabled = page === 0;
      $('next-button').disabled = !result.has_more || !state.next;
      $('export-button').disabled = !state.people.length;
      renderFilterChips(filters);
      updateFilterCount();
      $('live-status').textContent = state.people.length ? state.people.length + (state.people.length === 1 ? ' pessoa nesta página.' : ' pessoas nesta página.') : 'Nenhuma pessoa encontrada. Tente ajustar os filtros.';
    } catch (error) {
      if (error.name === 'AbortError' || generation !== state.generation) return;
      if (error.status === 401) requireLogin(() => search(filters, cursor, page));
      else showNotice(error.message || 'Não foi possível pesquisar. Confira sua conexão.');
    } finally {
      if (generation === state.generation) {
        state.controller = null;
        setLoading(false);
        $('export-button').disabled = !state.people.length;
      }
    }
  }

  function resetSearch() {
    state.generation += 1;
    if (state.controller) state.controller.abort();
    state.controller = null;
    state.filters = null;
    state.people = [];
    state.page = 0;
    state.next = null;
    state.history = [null];
    $('search-form').reset();
    $('results-list').replaceChildren();
    $('active-filters').replaceChildren();
    $('active-filters').hidden = true;
    $('results-toolbar').hidden = true;
    $('empty-state').hidden = true;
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
    if (state.detailController) state.detailController.abort();
    const controller = new AbortController();
    state.detailController = controller;
    const title = node('h2', 'progress-label', 'Carregando informações…');
    title.id = 'person-title';
    $('person-content').replaceChildren(title);
    openDialog('person-dialog');
    try {
      const response = await post('/api/portal/person', {documento}, controller.signal);
      const result = await response.json();
      if (state.detailController !== controller) return;
      setSignedIn(true);
      renderPerson(result.person || result);
    } catch (error) {
      if (error.name === 'AbortError') return;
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
    $('export-scope').textContent = 'Até ' + numberFormat.format(limit) + ' pessoas do filtro aplicado, a partir do início do resultado. Por pessoa: até ' + recordLimit + ' telefones, ' + recordLimit + ' endereços e ' + recordLimit + ' auxílios. O arquivo pode conter mais de uma linha por pessoa.';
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
      const response = await post('/api/portal/export', {...settings, filters: {...state.filters}}, controller.signal);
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
      const response = await request('/api/portal/status');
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
  $('next-button').addEventListener('click', () => { if (state.next && state.filters) search({...state.filters}, state.next, state.page + 1); });
  $('previous-button').addEventListener('click', () => { if (state.page > 0 && state.filters) search({...state.filters}, state.history[state.page - 1], state.page - 1); });
  $('about-button').addEventListener('click', () => openDialog('about-dialog'));
  document.querySelectorAll('[data-close-dialog]').forEach((button) => button.addEventListener('click', () => closeDialog(button.dataset.closeDialog)));

  $('session-button').addEventListener('click', async () => {
    if (!state.signedIn) { requireLogin(); return; }
    $('session-button').disabled = true;
    try {
      await request('/api/portal/session', {method: 'DELETE'});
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
      await post('/api/portal/session', {api_key: key}, controller.signal);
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
  $('person-dialog').addEventListener('close', () => { if (state.detailController) state.detailController.abort(); });
  $('export-dialog').addEventListener('close', () => { if (state.exportController) state.exportController.abort(); });
  $('export-button').addEventListener('click', () => { if (!state.filters || !state.people.length) return; $('export-error').hidden = true; exportSettings(); openDialog('export-dialog'); });
  $('export-form').addEventListener('change', exportSettings);
  $('export-form').addEventListener('submit', (event) => { event.preventDefault(); exportResults(); });

  const tip = $('search-tip');
  globalThis.LeitorPortal = {
    request, post, requireLogin, setActiveView, setServiceStatus,
    isSignedIn: () => state.signedIn,
    onStatus(listener) { extensionListeners.status.push(listener); if (state.status) listener(state.status); },
    onSession(listener) { extensionListeners.session.push(listener); },
  };
  tip.textContent = 'Use partes do nome ou abreviações: av, qd, cj, st.';
  refreshStatus();
})();
