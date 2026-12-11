# APIs do portal no Insomnia

Ao iniciar `scripts/servir_portal.py` com `--database`, `--index`, `--acervo-database` e `--acervo-index`, as duas APIs e a interface ficam disponíveis no mesmo processo e porta. O navegador usa a camada web `/web/portal/...`; as APIs de integração `/api/portal/...` exigem uma chave própria. O backend chama a API privada em processo via ASGI, sem abrir outro servidor ou porta. O servidor permanece em `127.0.0.1`.

O site continua usando `~/.config/leitor-dados/portal.key`. Para o Insomnia, use a nova chave `~/.config/leitor-dados/portal-api.key`, criada ao iniciar a versão atual. A opção `--api-key-file` permite outro arquivo; com uma chave de site personalizada, a chave da API fica ao lado dela por padrão. As duas chaves precisam ser diferentes. A integração não envia a chave de login do site.

## Endereço e coleção

Com o túnel já usado pelo projeto, a URL no Insomnia do Windows é `http://127.0.0.1:18080`. No próprio Linux, é `http://127.0.0.1:8080`.

Importe [config/portal-insomnia.example.json](../config/portal-insomnia.example.json) em **Import → File**. O arquivo usa Postman v2.1, um formato aceito pelo Insomnia. Defina as variáveis importadas no ambiente da coleção:

| Variável | Valor |
| --- | --- |
| `base_url` | `http://127.0.0.1:18080`, sem barra final, para o túnel no Windows |
| `api_key` | Chave de integração de `~/.config/leitor-dados/portal-api.key` |
| `documento` | Documento de teste autorizado; o exemplo versionado é fictício |
| `consulta` | Texto da consulta |

A chave versionada está vazia. Preencha a chave somente no ambiente local do cliente. O arquivo de exemplo deve continuar sem credenciais reais. Referência de importação: [documentação do Insomnia](https://developer.konghq.com/insomnia/import-export/).

## Autenticar uma vez por sessão

Envie **Acesso → 01 - Entrar**. A chamada é `POST /api/portal/session`, com cabeçalhos `Content-Type: application/json` e `X-API-Key: SUA_CHAVE_DE_INTEGRACAO`. O corpo é:

```json
{}
```

Uma resposta `200` cria um cookie `HttpOnly`. Mantenha habilitados o armazenamento e o envio de cookies no Insomnia; esse é seu comportamento padrão, conforme a [documentação de cookies](https://developer.konghq.com/insomnia/test/). Nas configurações de autenticação, herde a configuração **API Key** da coleção: nome `X-API-Key`, valor da variável `api_key`, localização no cabeçalho. Se a importação não preservar essa configuração, adicione o cabeçalho manualmente. Todas as chamadas de integração exigem esse cabeçalho, inclusive o login e o status. As consultas exigem também o cookie recebido no login. A chave não vai no JSON da busca nem na URL.

Use apenas um cabeçalho `X-API-Key` por chamada: escolha a autenticação herdada ou um cabeçalho manual. Cabeçalhos duplicados são recusados. Coleções antigas devem ser reimportadas ou ajustadas para esse contrato; enviar somente o cookie antigo não autentica a API de integração.

O navegador e o Insomnia têm cookies e credenciais separados. Um cookie do site não permite chamar as APIs de integração sem `X-API-Key`. O cookie nativo da API também não autentica a camada web: o backend exige uma sessão web assinada, com outro nome e caminho. A chave de integração nunca é incluída no HTML ou JavaScript.

Envie **02 - Estado das APIs e sessão**. `auth_required: false` confirma a sessão; `state` refere-se à pesquisa de pessoas, e `acervo.configured` indica se a outra base foi configurada. `GET /health/live` confirma somente o servidor HTTP. A sessão expira após oito horas ou ao reiniciar o servidor. Nesse caso, envie **Entrar** novamente. **99 - Sair** encerra a sessão.

## Chamadas disponíveis

Todos os caminhos da tabela são relativos a `base_url`. Os corpos prontos estão na coleção; as consultas usam JSON no corpo do `POST`.

| Método | Caminho | Função |
| --- | --- | --- |
| POST | `/api/portal/search` | Pesquisar pessoas na base unificada |
| POST | `/api/portal/person` | Detalhes de um documento na base de pessoas |
| POST | `/api/portal/export` | Exportar pessoas em XLSX ou PDF |
| GET | `/api/portal/acervo/status` | Estado e cobertura do acervo e do índice |
| POST | `/api/portal/acervo/sources` | Listar ou filtrar fontes |
| POST | `/api/portal/acervo/records` | Consultar uma fonte, com busca textual opcional |
| POST | `/api/portal/acervo/search` | Buscar nas fontes já indexadas |

Pessoas usam `filters`, `limit` e `cursor`; passe `next_cursor` da resposta na continuação, mantendo os filtros. Fontes e busca no acervo usam `after_id`; quando `has_more` for verdadeiro, continue com `next_after_id`. Uma janela vazia pode ter continuação. A consulta de registros exige um `source_id` obtido na lista de fontes.

As regras de ocultação, prévias limitadas e cobertura parcial do índice são as mesmas usadas pelo navegador. Exportações de pessoas retornam arquivos binários, não JSON, e não exportam o acervo bruto. `401` pede conferir a chave de integração e o login da API; a chave do site não serve como `X-API-Key`. `503` pode indicar índice ausente/incompatível, base indisponível, tempo de consulta ou concorrência. Para o acervo, confira `/api/portal/acervo/status` antes de iniciar outra indexação.
