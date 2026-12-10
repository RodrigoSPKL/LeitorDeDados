# Limpeza física do acervo

`scripts/limpar_acervo.py` cria uma base nova, sem os registros que não serão exibidos. O banco atual já apresentou corrupção; por isso ele permanece intacto como cópia de segurança, e o portal passa a usar `Personas_Limpa.sqlite` depois da conclusão. Não há exclusão de arquivos originais, `SALVOS`, compactados ou backups.

## Regras de exclusão

O programa aplica a mesma política da apresentação:

- Objeto JSON com somente `texto` e valor exatamente vazio.
- Os títulos completos `Legal Entity Data - Basic` e `01 - Dados de Pessoa Física - Básico`, com espaços externos desconsiderados.
- Texto composto apenas por espaços e pelo menos três travessões `—` ou pontos médios `·`.
- Fonte com exatamente um registro, formato `binary`, tipo `arquivo_bloco`, ordem `1`, BLOB não nulo e JSON exatamente `{"bloco":1,"bytes":N}`, com inteiros válidos e tamanho igual ao BLOB. Isso inclui arquivos binários vazios quando a representação é coerente.

Apenas conter os campos `bloco` e `bytes` não basta. Uma linha tabular com esses nomes, descritor com campos adicionais, fonte com vários blocos, metadados incoerentes ou representação truncada é preservada. Textos compostos só por espaços e os demais dados significativos continuam preservados. Não há deduplicação: todas as ocorrências restantes são copiadas.

Fontes binárias de bloco único confirmado também deixam de aparecer na lista do portal após atualizar e reiniciar o servidor, antes mesmo de concluir a cópia. Essa classificação usa metadados e acesso por chave primária, sem carregar o conteúdo do anexo. Fontes com registros ilegíveis ou classificação incerta permanecem na lista. Os contadores antigos continuam representando a importação até o portal usar a base limpa.

## Executar no Linux

Pause consultas e preparações de índice enquanto copia, para reduzir a disputa pelo HD. Use `tmux` se quiser desconectar o SSH mantendo a limpeza em execução.

```bash
PROJETO="$HOME/LeitorDeDados-linux"
HD="/run/media/rodrigo/12TB"

git -C "$PROJETO" pull --ff-only &&
"$PROJETO/.venv-acervo-31216/bin/python" "$PROJETO/scripts/limpar_acervo.py" \
  --database "$HD/Personas-reconstruida/Personas.sqlite" \
  --output "$HD/Personas-reconstruida/Personas_Limpa.sqlite" \
  --cache-mib 1024 \
  --batch-size 20000 \
  --batch-mib 32
```

Sem `--output`, o nome padrão é `NOME_Limpa.sqlite` ao lado do original. Há uma passagem de leitura e cópia por lotes; os campos e BLOBs não são truncados. A operação pode levar bastante tempo nesse volume e exige espaço para a nova base. Se interromper, preserve a cópia, seu journal e `.build.lock` e repita o mesmo comando. Registros, contadores e checkpoint do lote são confirmados na mesma transação.

O progresso informa `processed_rows`, `kept_rows`, `removed_rows`, cada motivo de exclusão, `unreadable_rows`, `gap_count` e `removed_sources`. Trechos que não puderam ser lidos por corrupção têm contagem separada das exclusões por filtro. Eles também ficam registrados em `_limpeza_lacunas`, pelos IDs originais.

Depois da cópia, a etapa `verifying_clean_database` executa uma verificação SQLite obrigatória. No Linux x86_64, o comando tenta acelerar leituras descendentes com o helper existente de prefetch, em uma thread de leitura do próprio processo. Não precisa de `sudo`. Se essa aceleração falhar, a verificação continua; ela nunca é dispensada. `--sem-prefetch` desativa somente a aceleração opcional. A etapa pode continuar demorada em um HD; o heartbeat informa seu andamento.

Só utilize a saída após `clean_complete` ou `clean_database_ready`. O estado `partial` significa que a cópia foi verificada, mas existem intervalos da origem que não foram copiados. Esses dados continuam disponíveis no relatório e na API autenticada; o banner técnico foi retirado da tela. Uma cópia estruturalmente válida não comprova recuperação completa de uma origem corrompida, conforme as [limitações de recuperação do SQLite](https://www.sqlite.org/recovery.html).

Se precisar aplicar outra limpeza sobre uma cópia que já era parcial, use novamente o banco original preservado. O comando recusa essa origem parcial, para não perder a informação dos intervalos que faltavam antes da nova limpeza.

## Índice e portal da base limpa

A limpeza reorganiza os IDs para manter os controles do acervo consistentes. `fonte_id`, `ordem`, JSON, tipo, tabela e BLOBs dos registros mantidos são preservados. O campo adicional `id_original` guarda a proveniência anterior, inclusive ao limpar novamente uma base que já o contenha. `fontes.linhas` e `lotes` são reconstruídos; fontes sem registros restantes são removidas.

O índice antigo não corresponde à nova identidade e aos novos IDs. Depois da limpeza, prepare um índice novo:

```bash
PROJETO="$HOME/LeitorDeDados-linux"
HD="/run/media/rodrigo/12TB"

"$PROJETO/.venv-acervo-31216/bin/python" "$PROJETO/scripts/indexar_acervo.py" \
  --database "$HD/Personas-reconstruida/Personas_Limpa.sqlite" \
  --cache-mib 1024
```

Ele ficará em `Personas_Limpa_Pesquisa.sqlite`. O portal pode usar os lotes já indexados, mantendo o aviso de cobertura em preparação. A base limpa é de consulta: o importador recusa retomá-la como banco de carga, porque os checkpoints das fontes foram preservados apenas como proveniência.

Pare o portal anterior com `Ctrl+C` no terminal dele e execute:

```bash
PROJETO="$HOME/LeitorDeDados-linux"
HD="/run/media/rodrigo/12TB"

"$PROJETO/.venv-acervo-31216/bin/python" "$PROJETO/scripts/servir_portal.py" \
  --database "$HD/DF/DF_Unificada.sqlite" \
  --index "$HD/DF/DF_Pesquisa.sqlite" \
  --acervo-database "$HD/Personas-reconstruida/Personas_Limpa.sqlite" \
  --port 8080
```

Mantenha o túnel SSH aberto, acesse `http://127.0.0.1:18080/` no Windows e pressione `Ctrl+F5`.

Essa cópia evita aplicar DELETE e uma reconstrução diretamente no arquivo danificado. No SQLite, apagar linhas normalmente deixa páginas reutilizáveis no mesmo arquivo; a [documentação de VACUUM](https://www.sqlite.org/lang_vacuum.html) descreve esse comportamento. A saída da limpeza já é construída sem copiar os registros excluídos. O original preservado continua ocupando espaço e não é eliminado automaticamente.
