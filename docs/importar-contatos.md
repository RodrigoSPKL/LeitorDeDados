# Telefones e endereços em tabelas SQLite

O script `scripts/importar_contatos.py` importa os dois arquivos abaixo, separados por `|`, com cabeçalho. Não usa Docker nem carrega o arquivo inteiro na memória. É um fluxo independente do consolidador JSON, do catálogo e da API do projeto.

Para separar os telefones do DDD 61 e os endereços da UF DF em um novo banco, a partir de um estágio já carregado, consulte o [recorte de contatos](recorte-contatos.md). Ele não exige concluir a deduplicação da base nacional primeiro.

| Arquivo de entrada | Tabela | Campos de texto |
| --- | --- | --- |
| `TELS-Export.csv` | `telefones` | `tipo_pessoa`, `documento`, `ddd`, `telefone`, `fone_nota`, `classificacao`, `dtatualizacao`, `bloqueio`, `blacklist`, `cpfvalido`, `whatsapp` |
| `ENDS-Export.csv` | `enderecos` | `tipo_pessoa`, `documento`, `cep`, `uf`, `cidade`, `bairro`, `endereco`, `latitude`, `longitude`, `dtatualizacao` |

As colunas são físicas, do tipo `TEXT`. Zeros iniciais, campos vazios e espaços são preservados. Não há conversão de documento, telefone, CEP, coordenadas ou datas em números. A leitura segue as aspas e registros multilinha do CSV; quantidade incorreta de campos interrompe a carga. Os cabeçalhos e sua ordem precisam coincidir com os formatos acima.

O SHA-256 inclui os nomes e valores de todos os campos do registro, sem metadados da importação. Duas linhas idênticas entram uma vez em sua tabela; a mesma pessoa com telefone, endereço ou outro campo diferente continua com registros separados. Não há junção automática entre as duas tabelas nem unificação de formatos de telefone/documento.

## Executar no Linux

A extração dos RARs deve estar concluída. Aponte `--folder` diretamente para a pasta que contém os dois CSVs. O destino deve ficar fora dessa pasta. Os CSVs e o backup dos RARs são sempre preservados: este script não oferece exclusão de fontes.

Atualize o projeto e mantenha a sessão em `tmux` para poder desconectar o SSH:

```bash
PROJETO="$HOME/LeitorDeDados-linux"
git -C "$PROJETO" pull --ff-only
```

Se já estiver em uma sessão `tmux`, use o terminal dela. Caso contrário, depois de instalar `tmux`, entre com `tmux new -s contatos`. Mantenha o servidor ligado e sem suspensão durante o trabalho.

```bash
PROJETO="$HOME/LeitorDeDados-linux"
PASTA="/run/media/rodrigo/12TB/Cellphone/BASE DADOS TELEFONE E ENDEREÇO 15.03"

df -h "$PASTA"

"$PROJETO/.venv/bin/python" "$PROJETO/scripts/importar_contatos.py" \
  --folder "$PASTA/Exporta-Data-tels 2023_extraido" \
  --output "$PASTA/TelefonesEnderecos.sqlite" \
  --encoding auto \
  --cache-mib 4096 \
  --batch-size 100000
```

O script usa a biblioteca padrão do Python. Não exige novas dependências. Para sair de `tmux` sem parar a carga, pressione `Ctrl+B`, solte e pressione `D`. Para voltar: `tmux attach -t contatos`, ou o nome da sessão que já estava usando.

## Fases, retomada e espaço

1. **Leitura:** valida a codificação e carrega cada CSV em lotes confirmados em um banco de trabalho, sem um índice de hash atualizado a cada linha. O limite de linhas e um orçamento de memória limitam cada lote.
2. **Deduplicação:** cria as tabelas finais agrupando hash e campos completos. A ordenação pode usar arquivos temporários no disco de destino.
3. **Índices:** cria os índices de hash e de consulta depois da cópia, reduzindo manutenção de índices durante a leitura dos CSVs.
4. **Verificação:** executa `quick_check`, confere as contagens das tabelas e índices e recalcula os hashes dos registros. Somente depois publica o arquivo com o nome final.

Durante a carga existem `TelefonesEnderecos.sqlite.work/` e `TelefonesEnderecos.sqlite.parcial`, ao lado do destino. O diretório de trabalho guarda o estágio e os temporários de ordenação no mesmo HD, evitando usar o pequeno SSD do sistema para toda a ordenação. O arquivo `.lock` pode continuar existindo após o término; a reserva é liberada pelo sistema operacional quando o processo encerra.

Planeje espaço para CSVs, estágio, banco final, índices e temporários coexistirem. O espaço extra pode ser várias vezes o tamanho da entrada; depende dos registros e da ordenação, portanto não há um multiplicador que garanta o espaço necessário. O diretório de trabalho é mantido após a conclusão e não é necessário para consultar ou copiar o banco final.

Os logs de lotes indicam linhas lidas. Após deduplicar, as contagens indicam registros únicos, não pessoas únicas. Fases de ordenação, índices e verificação podem demorar sem percentual disponível. A CLI imprime `heartbeat` com a etapa e PID quando fica sem outra mensagem por cerca de 20 segundos; isso indica que o programa permanece aberto, não mede avanço do disco.

Se `checking_stage` ficar limitado a leituras de 4 KiB em um HD ocupado, com posições decrescentes, há um [teste opcional de leitura antecipada](prefetch-sqlite.md) que pode ser executado em outro terminal sem reiniciar a importação. O ganho precisa ser medido pelo avanço do importador; o auxiliar mantém as verificações existentes.

`--encoding auto` verifica o arquivo inteiro antes da carga para escolher BOM/UTF-8 ou, como alternativa, CP1252. Isso acrescenta leitura do HD e pode demorar antes do primeiro lote. A escolha automática é uma política, não uma identificação infalível da codificação. Se a codificação correta for conhecida, informe-a explicitamente desde a primeira execução, por exemplo `--encoding utf-8-sig`.

Se a detecção falhar, a mensagem identifica o arquivo e distingue NUL, alteração da fonte, erro de leitura com `errno` e codificações rejeitadas. Nas rejeições da política automática, informa a primeira posição inválida em bytes de cada codificação tentada, começando em zero, sem mostrar conteúdo dos registros. Isso não significa que a codificação correta tenha sido identificada. Erros de decodificação durante leitura com codificação explícita indicam uma posição no bloco lido, não necessariamente no arquivo inteiro.

Uma falha em `enderecos` não descarta os lotes de `telefones`. Atualize o projeto e repita o mesmo comando para obter o diagnóstico detalhado; a tabela já carregada aparece como `source_already_loaded` e seu CSV não é relido. Se a validação dos endereços já falhou antes de selecionar a codificação, ela será repetida e poderá levar vários minutos novamente. Preserve os arquivos de trabalho e mantenha `--encoding auto` na retomada; trocar a opção global faz a configuração divergir do trabalho existente. Não force outra codificação ou substituição de caracteres sem identificar a causa.

### Codificação por arquivo e recuperação de texto misto

É possível especificar `--enderecos-encoding` ou `--telefones-encoding` sem mudar o `--encoding` global salvo. Uma nova interpretação só é aceita para uma fonte incompleta, com zero linhas confirmadas e tabela de trabalho vazia, antes de existir banco final parcial. Uma opção que corresponde ao decoder já salvo também é aceita. A decisão fica registrada: novas execuções reutilizam a codificação, mesmo se a opção por arquivo for omitida. Fontes já carregadas não são reinterpretadas nem reimportadas.

Quando o arquivo apresenta UTF-8 válido em alguns trechos e bytes isolados de CP1252 em outros, há um modo explícito de recuperação: `utf-8-cp1252`. Ele mantém as sequências UTF-8 válidas e interpreta como CP1252 estrito somente os bytes que não formam UTF-8. Por exemplo, `C3 81` continua sendo `Á`, enquanto `C3` seguido de ASCII pode ser lido como `Ã`. Um byte isolado sem definição em CP1252 ainda causa erro; o modo não ignora registros nem insere caracteres de substituição.

Esse procedimento é uma regra de interpretação para uma origem irregular, não uma prova da intenção original de cada caractere. Sequências ambíguas são interpretadas como UTF-8. Os arquivos originais permanecem disponíveis para conferir e recuperar o conteúdo. O modo não é escolhido pela detecção automática.

Exemplo de retomada após os telefones terem sido concluídos e endereços continuar vazio:

```bash
PROJETO="$HOME/LeitorDeDados-linux"
PASTA="/run/media/rodrigo/12TB/Cellphone/BASE DADOS TELEFONE E ENDEREÇO 15.03"

"$PROJETO/.venv/bin/python" "$PROJETO/scripts/importar_contatos.py" \
  --folder "$PASTA/Exporta-Data-tels 2023_extraido" \
  --output "$PASTA/TelefonesEnderecos.sqlite" \
  --encoding auto \
  --enderecos-encoding utf-8-cp1252 \
  --cache-mib 4096 \
  --batch-size 100000
```

A fonte com codificação explícita é validada durante a leitura: não passa novamente pela detecção completa de UTF-8/CP1252 antes dos primeiros lotes. Cabeçalhos, estrutura CSV, identidade das fontes, checkpoints e verificações finais continuam sendo conferidos. A deduplicação usa os valores de texto resultantes da interpretação escolhida; representações em bytes diferentes que resultem nos mesmos campos de texto são consideradas o mesmo registro.

Para retomar, execute o mesmo comando, sem modificar os CSVs nem apagar os arquivos auxiliares. A leitura volta ao checkpoint confirmado do CSV, sem reprocessar seu prefixo inteiro. Se a interrupção ocorrer durante a cópia agrupada de uma tabela ou criação de um índice, essa operação ainda não confirmada pode precisar ser refeita. A retomada compara caminho, identidade, tamanho e data de modificação das fontes; não recalcula um hash do arquivo CSV inteiro. Mudança nesses metadados, cabeçalho incompatível ou saída de outro programa fazem o script recusar a retomada. Cache e tamanho de lote podem ser ajustados sem alterar o conteúdo pretendido.

Não apague `-journal`, `-wal` ou `-shm` de bancos em andamento. O modo de diário e a sincronização permanecem ativos. O desempenho real precisa ser medido no HD do servidor; os testes pequenos não representam estes CSVs de aproximadamente 126,5 GB.

### Falha SQLite durante a deduplicação

A mensagem identifica o código SQLite primário ou estendido, por exemplo `SQLITE_FULL`, `SQLITE_IOERR_READ` ou `SQLITE_NOMEM`, sem reproduzir SQL, conteúdo dos registros ou texto arbitrário de exceções. Nas operações longas, o evento `sqlite_error` informa também a operação e a tabela/índice conhecidos. Se uma tentativa de rollback, restauração ou fechamento falhar durante o tratamento de outro erro, o erro inicial é preservado. Falhas de limpeza que ocorram após uma operação bem-sucedida continuam sendo reportadas.

`SQLITE_FULL` pode indicar falta de espaço ou um limite de tamanho; `SQLITE_IOERR` identifica falhas de entrada/saída; `SQLITE_NOMEM` indica falha de alocação. Esses códigos ajudam a distinguir as causas, mas não substituem a conferência do espaço, montagem e mensagens do kernel. Espaço livre depois da falha não informa necessariamente quanto havia durante a ordenação: temporários podem ser removidos ao encerrar a operação.

Antes de repetir uma operação longa, guarde a última mensagem com o código e consulte:

```bash
PASTA="/run/media/rodrigo/12TB/Cellphone/BASE DADOS TELEFONE E ENDEREÇO 15.03"
df -h "$PASTA" /tmp
free -h
sudo journalctl -k --since "2 hours ago" --no-pager --case-sensitive=no \
  -g 'i/o error|buffer i/o|reset.*usb|exfat.*error|medium error|device offline|out of memory|oom-kill'
```

Mantenha as mesmas fontes, destino e opções de codificação na retomada. O estado `loaded` é confirmado no banco de trabalho antes de começar a deduplicação: se esse checkpoint continuar íntegro, a nova execução pula a leitura dos CSVs e a conferência inicial já concluída. A cópia agrupada de uma tabela que falhou antes do commit precisa ser refeita. Preserve o estágio, o parcial e os journals; eles fazem parte da retomada e recuperação.

A verificação padrão não compara cada chave de índice com sua linha da tabela. Para acrescentar essa comparação, informe `--full-integrity-check`; pode ser muito mais demorado no HD. Segundo a [documentação do SQLite](https://sqlite.org/pragma.html#pragma_quick_check), `quick_check` tem custo O(N), enquanto `integrity_check` tem custo O(N log N) e verifica também unicidade e correspondência entre índices e tabelas. A criação dos índices únicos já rejeita colisões de hash durante a construção; as duas verificações têm escopos diferentes.

## Consultar o arquivo concluído

Espere a mensagem `complete`. Os exemplos abaixo usam valores fictícios; troque-os pelo valor exato armazenado, incluindo zeros iniciais e a formatação existente.

```bash
BANCO="/run/media/rodrigo/12TB/Cellphone/BASE DADOS TELEFONE E ENDEREÇO 15.03/TelefonesEnderecos.sqlite"

sqlite3 -readonly -header -column "$BANCO" \
  "SELECT documento, ddd, telefone, whatsapp FROM telefones LIMIT 10;"

sqlite3 -readonly -header -column "$BANCO" \
  "SELECT * FROM telefones WHERE ddd='61' AND telefone='000000000' LIMIT 10;"

sqlite3 -readonly -header -column "$BANCO" \
  "SELECT * FROM enderecos WHERE documento='00000000000' LIMIT 10;"

sqlite3 -readonly -header -column "$BANCO" \
  "SELECT documento, cep, uf, cidade, endereco FROM enderecos WHERE uf='DF' AND cidade='CIDADE FICTICIA' LIMIT 10;"
```

Há índices para `telefones(documento)`, `telefones(ddd, telefone)`, `telefones(telefone)`, `enderecos(documento)`, `enderecos(cep)` e `enderecos(uf, cidade)`. Use igualdade sobre os campos originais para aproveitar esses índices. Aplicar `REPLACE`, `CAST` ou `LIKE '%trecho%'` à coluna na consulta pode exigir uma varredura. O índice composto de UF/cidade também pode atender filtros somente por UF.

O arquivo final pode ser copiado sozinho e aberto com SQLite em outro computador. Os arquivos de trabalho, CSVs e RARs não precisam acompanhá-lo. Nenhum dado real é enviado ao GitHub; o repositório recebe apenas o importador, testes fictícios e documentação.
