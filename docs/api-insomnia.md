# APIs do portal no Insomnia

Ao iniciar `scripts/servir_portal.py` com `--database`, `--index`, `--acervo-database` e `--acervo-index`, as duas APIs e a interface ficam disponíveis no mesmo processo, porta e chave. As APIs já funcionam sem abrir o navegador. O servidor permanece em `127.0.0.1`; não é preciso abrir portas do Linux na rede.

## Endereço e coleção

Com o túnel já usado pelo projeto, a URL no Insomnia do Windows é `http://127.0.0.1:18080`. No próprio Linux, é `http://127.0.0.1:8080`.

Importe [config/portal-insomnia.example.json](../config/portal-insomnia.example.json) em **Import → File**. O arquivo usa Postman v2.1, um formato aceito pelo Insomnia. Defina as variáveis importadas no ambiente da coleção:

| Variável | Valor |
| --- | --- |
| `base_url` | `http://127.0.0.1:18080`, sem barra final, para o túnel no Windows |
| `api_key` | Sua chave local de `~/.config/leitor-dados/portal.key` |
| `documento` | Documento de teste autorizado; o exemplo versionado é fictício |
| `consulta` | Texto da consulta |

A chave versionada está vazia. Preencha a chave somente no ambiente local do cliente. O arquivo de exemplo deve continuar sem credenciais reais. Referência de importação: [documentação do Insomnia](https://developer.konghq.com/insomnia/import-export/).

## Autenticar uma vez por sessão

Envie **Acesso → 01 - Entrar**. A chamada é `POST /api/portal/session`, com cabeçalho `Content-Type: application/json` e corpo:

```json
{"api_key":"SUA_CHAVE_LOCAL"}
```

Uma resposta `200` cria um cookie `HttpOnly`. Mantenha habilitados o armazenamento e o envio de cookies no Insomnia; esse é seu comportamento padrão, conforme a [documentação de cookies](https://developer.konghq.com/insomnia/test/). O navegador e o Insomnia têm sessões independentes. Nas configurações de autenticação das requisições, use **No Auth**; o cookie fará a autenticação. Estas rotas não usam Bearer nem o cabeçalho `X-API-Key` da API legada `/v1/search`.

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

As regras de ocultação, prévias limitadas, autenticação e cobertura parcial do índice são as mesmas usadas pelo navegador. Exportações de pessoas retornam arquivos binários, não JSON, e não exportam o acervo bruto. `401` pede novo login; `503` pode indicar índice ausente/incompatível, base indisponível, tempo de consulta ou concorrência. Para o acervo, confira `/api/portal/acervo/status` antes de iniciar outra indexação.
