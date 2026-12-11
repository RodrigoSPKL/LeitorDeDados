(() => {
  'use strict';

  const messages = {400: 'Confira os campos da pesquisa e tente novamente.', 401: 'Entre para continuar a pesquisa.', 403: 'Seu acesso não permite realizar esta ação.', 404: 'Esta informação ainda não está disponível.', 409: 'A base está sendo preparada. Tente novamente em alguns instantes.', 413: 'Esse resultado é muito grande. Reduza a quantidade de pessoas ou refine os filtros.', 415: 'Envie os campos como JSON.', 422: 'Confira os campos informados. Use pelo menos duas letras ou três números.', 429: 'Há muitas consultas em andamento. Aguarde um instante e tente novamente.', 503: 'A pesquisa está temporariamente indisponível. Tente novamente em instantes.', 504: 'Essa pesquisa demorou mais que o esperado. Acrescente um filtro para torná-la mais específica.'};

  async function call(acao, dados = {}, {signal} = {}) {
    let response;
    try {
      response = await fetch('/web/portal', {
        method: 'POST', credentials: 'same-origin', cache: 'no-store',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({acao, dados}), signal,
      });
    } catch (error) {
      if (error.name === 'AbortError') throw error;
      throw new Error('Não foi possível conectar ao Acervo. Confira sua conexão e tente novamente.');
    }
    if (!response.ok) {
      const error = new Error(messages[response.status] || 'Não foi possível concluir a solicitação. Tente novamente.');
      error.status = response.status;
      throw error;
    }
    // Preserve Response for JSON pages as well as binary XLSX/PDF downloads.
    return response;
  }

  globalThis.LeitorAPI = Object.freeze({call});
})();
