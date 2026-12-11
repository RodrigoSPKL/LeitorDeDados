# Exportar todos os resultados da pesquisa

O botão Exportar abre com **Todos os resultados da pesquisa** selecionado.
O servidor percorre as páginas desde o início dos filtros atuais, gera o arquivo
e inclui todos os resultados disponíveis das consultas de pessoas e acervo.
A página que está aberta no navegador não limita a exportação.

Ao desmarcar essa opção e informar uma quantidade, a contagem também começa
no início do filtro. A ordem é pessoas e, em seguida, registros do acervo,
preservando a ordem de cada consulta e as colunas da lista.

A operação autenticada na rota comum `POST /api/portal` é:

```json
{
  "acao": "resultados.exportar",
  "dados": {
    "format": "xlsx",
    "filters": {"q": "EXEMPLO FICTICIO"},
    "archive_query": "EXEMPLO FICTICIO",
    "scope": "search",
    "limit": null
  }
}
```

`format` aceita `xlsx` ou `pdf`. `limit: null` solicita todos os resultados;
um inteiro solicita até essa quantidade. O site usa seu helper `/web/portal`.
As credenciais e sessões existentes continuam necessárias.

As consultas são lidas em lotes e o arquivo é montado em disco temporário.
O Excel abre novas abas ao atingir o limite de linhas de uma planilha.
Os registros auxiliares ocultos continuam excluídos. Falhas de consulta abortam
o download, evitando entregar um arquivo parcial como se estivesse completo.

A exportação segue o escopo das buscas: os filtros estruturados se aplicam
às pessoas; o acervo usa o termo textual escolhido pela tela e validado no
backend. Índices parciais continuam limitando a cobertura disponível. Essa
condição aparece no resumo do arquivo e no cabeçalho `X-Export-Coverage`.
`X-Exported-Records` informa o total efetivamente exportado.

Após atualizar o projeto no Linux, reinicie o processo do portal, atualize a
página com Ctrl+F5 e entre novamente.
