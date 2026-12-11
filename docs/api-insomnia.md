# API comum do portal e helper das telas

O portal atende em um único processo e porta. Todas as operações de integração usam **POST `/api/portal`**; todas as chamadas do navegador usam **POST `/web/portal`**. O corpo tem sempre `acao` e `dados`. Login, logout, status, buscas, detalhes e exportações compartilham esse contrato. As rotas especificas de cada operação ficam na aplicação privada ASGI do backend, sem outro listener TCP.

## Arquivos centrais

- `leitor_dados/portal_api_helper.py`: registro imutavel de operações, método/rota internos e validação dos campos de cada operação.
- `leitor_dados/portal_gateway.py`: autenticação, sessão web assinada, limite de corpo, origem permitida e encaminhamento interno.
- `leitor_dados/static/api-helper.js`: única chamada `fetch` das telas, transporte, cookie, erros HTTP e cancelamento.
- `portal.js` e `acervo.js`: telas que enviam apenas operação e campos ao helper.

Exemplo de uma tela, depois do login do site:

```javascript
const resposta = await LeitorAPI.call('pessoas.buscar', {
  filters: {q: 'EXEMPLO FICTICIO'},
  limit: 10,
  cursor: null
});
const resultado = await resposta.json();
```

O helper retorna `Response`, preservando tanto JSON quanto downloads XLSX/PDF. A chave de integração nunca vai para esse JavaScript. A API privada valida novamente autenticação, tipos, limites e acesso SQLite; o registro de operações não aceita URL, SQL ou método HTTP escolhidos pelo cliente.

## Insomnia

Com o tunel usado pelo projeto, `base_url` e `http://127.0.0.1:18080` no Windows. No próprio Linux, use `http://127.0.0.1:8080`. Importe [config/portal-insomnia.example.json](../config/portal-insomnia.example.json) em **Import ? File**. O formato Postman v2.1 e aceito pelo Insomnia, conforme sua [documentacao](https://developer.konghq.com/insomnia/import-export/).

Configure `base_url`, `api_key`, `documento` e `consulta` no ambiente local. `api_key` recebe a chave de integração de `~/.config/leitor-dados/portal-api.key`. O arquivo versionado mantêm essa chave vazia e os dados de exemplo ficticios. O site continua usando a chave diferente `~/.config/leitor-dados/portal.key`.

Todas as chamadas da coleção enviam o cabeçalho `X-API-Key`, herdando a configuração **API Key** da coleção. Se precisar configurar manualmente, use somente um cabeçalho desse nome. Chave duplicada, chave do site ou chave enviada apenas no JSON/URL não autenticam a API de integração.

Primeiro envie `POST {{base_url}}/api/portal`, com `Content-Type: application/json`, `X-API-Key` e este corpo:

```json
{"acao":"auth.entrar","dados":{}}
```

A resposta `200` cria um cookie `HttpOnly`. Mantenha o armazenamento e envio de cookies habilitados no Insomnia, como descrito na [documentacao de cookies](https://developer.konghq.com/insomnia/test/). As consultas exigem tanto a chave no cabeçalho quanto o cookie da sessão. Ao reiniciar o servidor ou expirar a sessão de oito horas, envie `auth.entrar` novamente. O navegador usa outro cookie, assinado pelo backend; cookies nativos e web não se substituem.

Depois, envie a busca para **a mesma URL**:

```json
{
  "acao": "pessoas.buscar",
  "dados": {"filters": {"q": "EXEMPLO FICTICIO"}, "limit": 10, "cursor": null}
}
```

Para o acervo, altere apenas o corpo:

```json
{
  "acao": "fontes.buscar",
  "dados": {"q": "EXEMPLO FICTICIO", "after_id": 0, "limit": 10}
}
```

## Operacoes

| acao | dados |
| --- | --- |
| `auth.entrar` | `{}` na integração; no site, o campo `api_key` com a chave informada pelo usuario |
| `auth.sair` | `{}` |
| `status` | `{}`: estado da pesquisa de pessoas e configuração do acervo |
| `saude` | `{}`: confirma apenas que o servidor HTTP esta ativo |
| `pessoas.buscar` | `filters`, `limit` e `cursor` |
| `pessoas.detalhes` | `documento` |
| `pessoas.exportar` | `format` (`xlsx` ou `pdf`), `filters` e `limit` |
| `fontes.status` | `{}`: cobertura e estado do indice do acervo |
| `fontes.listar` | `q` opcional, `after_id` e `limit` |
| `fontes.registros` | `source_id`, `q` opcional, `after_id` e `limit` |
| `fontes.buscar` | `q`, `after_id` e `limit` |

As respostas mantêm os mesmos campos das consultas anteriores, sem um novo envelope. Pessoas retornam `next_cursor`; envie esse valor em `dados.cursor` mantendo os filtros. Fontes/acervo retornam `next_after_id`; use-o em `dados.after_id` quando `has_more` for verdadeiro. Uma janela vazia pode ter continuação. Os registros exigem um `source_id` da lista de fontes. Exportacoes retornam arquivos binarios, não JSON.

A cobertura parcial do indice, as prévias limitadas, as regras de ocultacao e os limites por consulta permanecem iguais. `401` pede conferir chave e sessão; `415` pede corpo JSON; `422` pede conferir `acao` e os campos de `dados`; `503` pode indicar indice ou base indisponivel. As antigas URLs publicas com sufixos por operação não sao mais usadas; reimporte a coleção atualizada. O healthcheck técnico `GET /health/live` continua disponível para monitoramento do processo.
