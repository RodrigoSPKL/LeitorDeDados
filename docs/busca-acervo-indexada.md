# Busca indexada do acervo

A busca global anterior percorria `registros.dados` a cada consulta. Dividir essa leitura em janelas tornava o progresso visível, mas não eliminava o custo de reler centenas de milhões de registros. A busca padrão agora usa um índice separado: encontra IDs candidatos e confere apenas esses registros no banco original, pela chave primária.

O original permanece somente para leitura. O índice guarda os termos de busca e seus IDs, sem copiar o conteúdo completo de cada linha. Continua contendo informação privada e não deve ser publicado no GitHub.

## Preparar uma vez no Linux

Execute em um terminal separado do portal:

```bash
PROJETO="$HOME/LeitorDeDados-linux"
HD="/run/media/rodrigo/12TB"

git -C "$PROJETO" pull --ff-only &&
"$PROJETO/.venv-acervo-31216/bin/python" "$PROJETO/scripts/indexar_acervo.py" \
  --database "$HD/Personas-reconstruida/Personas.sqlite" \
  --output "$HD/Personas-reconstruida/Personas_Pesquisa.sqlite" \
  --cache-mib 1024 \
  --batch-size 20000 \
  --batch-mib 16
```

O destino padrão, quando `--output` é omitido, é `NOME_Pesquisa.sqlite` ao lado da base. O arquivo do índice precisa ser diferente do original. Não altere ou substitua a base durante a preparação ou consulta.

Essa preparação precisa ler o acervo uma vez e exige espaço adicional. Pode demorar horas no HD; o benefício é não repetir essa leitura em cada busca. O tamanho do índice depende dos dados e pode superar o tamanho do banco original. Não há estimativa confiável para o acervo real a partir de uma amostra pequena. Um SSD pode melhorar as leituras do índice, mas só escolha esse destino após conferir sua capacidade; o NVMe de 223 GB pode não comportar este acervo.

O progresso informa posição por IDs, linhas examinadas, indexadas, ocultadas, intervalos não lidos e velocidade média. As linhas ocultadas pelas regras de apresentação não são indexadas. Texto completo, inclusive depois dos 8.192 caracteres da prévia, participa da indexação. Bytes de anexos não são pesquisados.

É possível interromper com `Ctrl+C` e repetir **o mesmo comando**. Inserções dos dois índices, intervalos não lidos e checkpoint são confirmados na mesma transação; lotes confirmados não são repetidos. Preserve o índice e os arquivos `-wal`, `-shm`, `-journal` e `.build.lock`. O bloqueio de escritor é liberado pelo sistema quando o processo termina; não é necessário apagar seu arquivo.

Para manter a preparação após desconectar o SSH, use uma sessão `tmux`. Se necessário, instale `tmux` com `sudo apt-get install -y tmux`, abra `tmux new -A -s acervo-indice` e execute o comando dentro dela. Para sair mantendo o processo ativo, pressione `Ctrl+B`, solte e pressione `D`; para voltar, use `tmux attach -t acervo-indice`.

## Reiniciar o portal

Encerre o processo anterior do portal com `Ctrl+C` no terminal dele. Em outro terminal Linux, execute:

```bash
PROJETO="$HOME/LeitorDeDados-linux"
HD="/run/media/rodrigo/12TB"

"$PROJETO/.venv-acervo-31216/bin/python" "$PROJETO/scripts/servir_portal.py" \
  --database "$HD/DF/DF_Unificada.sqlite" \
  --index "$HD/DF/DF_Pesquisa.sqlite" \
  --acervo-database "$HD/Personas-reconstruida/Personas.sqlite" \
  --acervo-index "$HD/Personas-reconstruida/Personas_Pesquisa.sqlite" \
  --port 8080
```

`--acervo-index` é opcional se o índice tiver o nome padrão. A configuração equivalente é `PORTAL_ACERVO_INDEX`. Os parâmetros da pesquisa de pessoas permanecem independentes.

No Windows, mantenha o túnel SSH aberto e acesse `http://127.0.0.1:18080/`. Use `Ctrl+F5` depois de atualizar o código. Na aba **Analisar fontes**, faça a consulta pelo campo de busca. Os contadores técnicos da preparação permanecem na API autenticada e no terminal do indexador; o painel técnico foi retirado da interface. Uma nova pesquisa consulta os lotes disponíveis naquele momento, sem reiniciar o portal a cada lote.

A consulta pode usar o prefixo já confirmado enquanto o índice cresce. Até ele terminar, a ausência de um resultado não significa ausência no restante do acervo. Repita a busca depois que a cobertura avançar. O estado `partial` significa preparação terminada com intervalos que não puderam ser indexados; esse aviso permanece mesmo em consultas sem resultados.

Sem índice válido, a busca global retorna uma orientação para prepará-lo. Ela **não inicia automaticamente a varredura lenta**. Para diagnóstico ou uso deliberado, `--acervo-scan` habilita o modo anterior; não pode ser combinado com `--acervo-index`. A navegação e busca dentro de uma fonte continuam disponíveis sem índice global.

## Como a consulta é acelerada

O índice usa [FTS5 do SQLite](https://www.sqlite.org/fts5.html), em tabelas sem cópia do conteúdo e sem posições dos termos. Há dois caminhos:

- Texto: trigramas do JSON completo após `casefold()`. A consulta intersecta trigramas necessários e verifica a sequência literal no original. Candidatos com os mesmos trigramas fora de ordem não são mostrados.
- Números com nove ou mais dígitos ASCII consecutivos: termos de nove dígitos. Isso evita depender apenas dos mil trigramas numéricos possíveis, que podem ter listas enormes em um acervo de documentos e telefones.

Zeros iniciais são preservados. A pesquisa continua literal, sem diferenciar maiúsculas/minúsculas; acentos, pontuação e espaços continuam significativos. Não interpreta sinônimos nem remove a formatação de números. A consulta indexada exige pelo menos três caracteres após a conversão de caixa. Números menores que nove dígitos usam trigramas. Um termo muito amplo ainda pode custar mais do que um identificador seletivo.

Expressões FTS são construídas de termos literais delimitados e nunca recebem operadores digitados pelo usuário. A expressão usa no máximo 64 termos necessários; o texto completo sempre é conferido no registro candidato. Linhas com volume numérico excepcional recebem uma marcação para verificação adicional, sem perder possíveis correspondências por um limite de extração.

Cada janela examina até 500 candidatos, com prazo cooperativo de cinco segundos. A tela mantém contadores e controles dos resultados; os metadados de cobertura permanecem na API e nos logs. Há continuação quando candidatos não confirmados ainda restam. A espera física por disco pode ultrapassar um prazo cooperativo.

O índice usa WAL e transações com `synchronous=FULL`, permitindo consultas aos lotes já confirmados durante a construção. Não executa uma otimização integral demorada nem uma nova varredura de integridade do original ao finalizar. Configuração, estrutura e identidade da origem são conferidas; isso não transforma um banco de origem corrompido em íntegro.

Corrupção SQLite e registros ausentes ou inconsistentes dentro de um lote de origem validado deixam o restante daquele lote explicitamente não indexado. Erros de metadados, mudança de arquivo e I/O não são tratados como intervalos puláveis. Nenhum registro original é apagado, movido ou reparado.

## Após reiniciar e remontar o mesmo HD

O índice compara a identidade do arquivo da origem, incluindo dispositivo e inode. Se a montagem atribuir outro inode ao mesmo arquivo, a consulta pode retornar `stale`, mesmo mantendo caminho, tamanho e data. A revalidação explícita abaixo é destinada à remontagem conhecida do mesmo arquivo, sem edição ou substituição da origem:

```bash
"$PROJETO/.venv-acervo-31216/bin/python" "$PROJETO/scripts/revalidar_indice_acervo.py" \
  --database "$HD/Personas-reconstruida/Personas.sqlite" \
  --index "$HD/Personas-reconstruida/Personas_Pesquisa.sqlite" \
  --aceitar-remontagem
```

O comando abre a origem somente para leitura, valida esquemas, Unicode, caminho, tamanho, data e contadores dos lotes e fontes. Usa a mesma reserva de escritor da indexação, preserva as postagens, o checkpoint e os intervalos não indexados e muda somente a identificação e os metadados de proveniência do índice. Não inicia nem refaz a indexação. Depois, atualize a página e faça uma nova busca. A cobertura continua sendo a parte já preparada; `building` não se torna `ready` por essa revalidação.

Essa conferência de metadados **não é um checksum integral dos registros** nem valida páginas de dados corrompidas. Em índices antigos, sem uma impressão de controle anterior, a opção expressa que o operador reconhece a remontagem do mesmo arquivo. Uma impressão SHA-256 dos metadados de controle fica registrada para as próximas revalidações. O comando recusa tamanho, data, caminho ou contadores divergentes, estrutura inválida e diferenças na impressão de controle já registrada. Preserve o índice e seus journals/WAL em caso de falha.

## Repetir a comparação com dados fictícios

```bash
"$PROJETO/.venv-acervo-31216/bin/python" "$PROJETO/scripts/benchmark_busca_acervo.py" \
  --work-dir "$HOME/benchmark-acervo" \
  --rows 50000 \
  --repeats 3
```

O script cria e remove somente sua pasta temporária de dados fictícios, compara os IDs encontrados e informa tempo mediano, tamanho e quantidade de registros examinados. Não lê o acervo real nem determina uma previsão para os 503 milhões de itens. A [documentação de validação](validacao.md) registra a execução de referência.
