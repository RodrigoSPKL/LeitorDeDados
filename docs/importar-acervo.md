# Um SQLite com IDs e todas as ocorrências, preservando fontes em SALVOS

Este fluxo cria `PASTA/NOME_DA_PASTA.sqlite`. Por exemplo, a pasta `Personas` gera `Personas/Personas.sqlite`, sem Docker ou servidor de banco. Cada ocorrência recebe seu próprio `id INTEGER PRIMARY KEY`. Linhas iguais na mesma fonte ou em fontes diferentes permanecem no banco. A retomada reconhece o que já confirmou e não acrescenta novamente os mesmos lotes.

O fluxo é separado do `consolidar_sqlite.py`, que deduplica e pode apagar fontes. **Este importador não deduplica nem apaga arquivos de origem.** Após a leitura e conferência, move os arquivos completos para uma única pasta `SALVOS` na raiz. Fontes que falharam permanecem onde estavam, com os lotes já confirmados disponíveis para retomada. Os compactados ainda não extraídos ficam fora da carga e continuam preservados.

## Instalação e execução no Ubuntu

Mantenha o projeto fora da pasta de dados:

```bash
PROJETO="$HOME/LeitorDeDados-linux"
git -C "$PROJETO" pull --ff-only &&
sudo apt-get install -y python3-venv mdbtools tmux &&
python3 -m venv "$PROJETO/.venv-acervo" &&
"$PROJETO/.venv-acervo/bin/python" -m pip install -r "$PROJETO/requirements-acervo.txt"
```

Para uma sessão que continue após desconectar o SSH:

```bash
tmux new -s importar-personas
```

Dentro dela, execute:

```bash
PROJETO="$HOME/LeitorDeDados-linux"
"$PROJETO/.venv-acervo/bin/python" -X faulthandler "$PROJETO/scripts/importar_acervo.py" \
  --folder "/run/media/rodrigo/12TB/Personas" \
  --encoding auto \
  --cache-mib 4096 \
  --batch-size 100000 \
  --batch-mib 64
```

Os 4 GiB de cache acima são adequados ao computador com aproximadamente 32 GiB de RAM usado neste projeto. O padrão do script é 1 GiB. O processo também usa memória para o lote, decodificação e leitores de planilhas. `Ctrl+B`, solte e `D` desconecta do tmux; `tmux attach -t importar-personas` retorna.

O ambiente `.venv-acervo` é dedicado a este comando e não precisa dos módulos opcionais do portal. Trocar apenas o interpretador por esse ambiente não altera os registros ou os checkpoints do SQLite.

Sem `--folder`, o programa usa a pasta atual. `--manter-fontes` importa e verifica sem mover os arquivos; repetir depois sem essa opção move as fontes já carregadas. Todas as execuções devem usar a mesma codificação e pasta. Não execute o extrator ou outro escritor sobre as fontes ou o banco durante a importação.

## O que entra no banco

| Formato | Representação |
| --- | --- |
| CSV/TSV | Cada registro lógico; a primeira linha é o cabeçalho. Aspas e campos com quebras de linha são interpretados. Cabeçalhos repetidos/vazios e linhas com largura diferente preservam todas as posições em `$colunas`/`$valores`, com tipo `csv_irregular`. Aspas malformadas interrompem aquela fonte. |
| TXT, SQL, HTML, PHP, XML, SVG, Markdown, PEM e outros textos conhecidos | Cada linha em `dados.texto`, incluindo linhas vazias. Linhas muito extensas são divididas em fragmentos com indicadores de continuação. Dumps SQL são guardados como texto; os INSERTs não são executados nem convertidos em tabelas SQL. Código e scripts não são executados. |
| SQLite `.db`/`.sqlite`/`.sqlite3` | Registros de todas as tabelas físicas; somente leitura. A fonte deve estar fechada, em DELETE e sem WAL/journal pendente. Views e tabelas virtuais são recusadas. BLOBs viram `$bytes_base64`. |
| XLSX | Leitor do acervo, com valores, fórmulas comuns e resultados salvos. Cabeçalhos de texto válidos nomeiam campos, até 16.384 colunas. Cabeçalho irregular transforma a aba em linhas posicionais, incluindo a primeira linha. Não calcula fórmulas. |
| XLS | Todas as abas com linhas de dados, por `xlrd` em modo sob demanda. A primeira linha contém os nomes dos campos. Conserva resultados salvos das fórmulas; o texto das fórmulas não está disponível nesse leitor. |
| DBF | Uma passagem pelos registros físicos, incluindo os marcados como excluídos. Decimais e marcadores numéricos especiais têm representação explícita. Memos exigem seus arquivos auxiliares; ausência/falha não é ignorada. |
| MDB/ACCDB | Tabelas exportadas por MDB Tools em modo de leitura, com conferência de contagem. Valores para os quais a ferramenta não distingue NULL de texto vazio recebem `$mdb_null_or_empty`. O arquivo Access original também é copiado integralmente em blocos BLOB para o próprio SQLite, preservando os bytes que permitem outra interpretação futura. |
| JPEG/JPG, PDF, EXE, arquivo sem extensão e demais formatos binários | Blocos de até 4 MiB em `registros.conteudo`, tipo `arquivo_bloco`. Não faz OCR, não executa programas nem transforma imagem/PDF em cadastros. Arquivos vazios também têm representação. |

Em XLS, uma célula formatada como data pode conter um número que não cabe numa data Python. Nessa situação, o importador preserva o registro e o valor em `$excel_serial`, com `$excel_datemode`, `$excel_date_unparsed` e `$excel_date_error`. Números não finitos usam a representação explícita de `cell_value`. Não inventa uma data nem substitui o valor por vazio. Datas aceitas pelo conversor mantêm a representação anterior, inclusive seriais negativos válidos; erros fora dessa conversão e advertências do leitor continuam bloqueando a fonte.

Nas abas XLSX posicionais, cada registro tem `$xlsx_posicional: true`, `$linha_excel` e `$valores` com todas as células daquela linha. Cabeçalhos numéricos, repetidos, vazios no interior, fórmula/erro ou com NUL acionam esse modo desde a primeira linha não vazia da aba. Cabeçalhos válidos mantêm nomes exatos, inclusive espaços; somente células `None` finais de apresentação são retiradas do cabeçalho. Uma linha posterior com valores além dos nomes conhecidos é preservada posicionalmente, sem alterar os registros nomeados anteriores. Linhas inteiramente vazias continuam sem gerar registros. O leitor estrito da consolidação é separado e mantém suas restrições. Checkpoints antigos de abas válidas conservam seu prefixo e ordem.

As imagens e o código encontrados fazem parte do acervo, mas não são confundidos com registros de pessoas. O campo `tipo` diferencia essas representações. O total de IDs inclui linhas de texto, registros tabulares e blocos binários; não é uma contagem de pessoas únicas.

Planilhas são importadas pelos dados das células, não por estilos, figuras ou layout. As fontes intactas ficam em `SALVOS`. Campos que exigem representação especial, como BLOB, data, decimal ou erro de célula, usam objetos JSON identificados em vez de conversões silenciosas.

MDB Tools tem limitações conhecidas de tamanho e de NULL/vazio: campos a partir do limite conservador de 199.999 bytes são recusados antes da conclusão, para impedir truncamento silencioso de versões antigas. Retomadas do MDB reexportam o prefixo da tabela em andamento, mas a fase de cópia binária retoma por byte. Os [utilitários do MDB Tools](https://github.com/mdbtools/mdbtools/tree/v1.0.1/src/util) fundamentam essas verificações. Não há execução dos comandos presentes nas fontes.

## Codificação sem substituição de caracteres

`auto` reconhece BOM e examina uma amostra limitada de texto para escolher UTF-8 ou CP1252. Essa é uma política, não uma identificação infalível. Não faz uma varredura integral antes da importação. Um byte incompatível que apareça depois interrompe a fonte, sem descartar caracteres ou movê-la. A codificação efetiva fica no checkpoint.

Uma codificação conhecida pode ser fixada desde o início com `--encoding cp1252` ou `--encoding utf-8-sig`. O codec explícito `utf-8-cp1252` interpreta sequências UTF-8 válidas normalmente e usa CP1252 estrito nos bytes rejeitados por UTF-8; é uma convenção para arquivos mistos, não uma correção universal. Bytes indefinidos também são recusados. Não mude arbitrariamente a codificação após confirmar registros.

## Velocidade e retomada

- Escrita sequencial por ID, sem hash de registro, deduplicação, ordenação global ou índices de pesquisa de campos durante a carga.
- `executemany` e transações limitadas por quantidade e payload. Os dados e o checkpoint do lote são confirmados na mesma transação.
- Em CSV/TXT, a posição de retomada é calculada quando o lote pede um checkpoint, antes de ler o próximo registro. Isso evita reconstruir o estado do decodificador para cada linha. O limite de MiB é um limiar: um registro pode ultrapassá-lo em até 32 MiB; objetos Python e cache consomem memória adicional.
- CSV/TXT retomam por posição do leitor, inclusive em registros CSV com quebras de linha. Não relê nem calcula hash de todo o prefixo já confirmado. Binários e DBF retomam por posição; Excel precisa reabrir a aba, e MDB reexporta sua tabela corrente.
- Cache configurável, páginas de 32 KiB para bancos novos, journal DELETE e `synchronous=EXTRA`. Não usa `OFF` para obter velocidade às custas das confirmações.
- Uma conferência `quick_check` após a fase de carga, antes das movimentações; não repete a verificação integral após cada arquivo. Uma geração já verificada é aproveitada na retomada se não houve nova carga.

As transações em lote amortizam o custo de sincronização descrito no [FAQ do SQLite](https://www.sqlite.org/faq.html#q19); a política de durabilidade está documentada no [PRAGMA synchronous](https://www.sqlite.org/pragma.html#pragma_synchronous). O HD mecânico e o formato exFAT continuam impondo limites físicos. O programa mostra linhas confirmadas, velocidade da execução atual e heartbeat durante fases longas; não inventa porcentagem de linhas que ainda não conhece.

O benchmark sintético `scripts/benchmark_acervo.py` compara o mesmo esquema/payload com uma confirmação por linha e com lotes. Em 2.000 linhas, lotes de 500 fizeram quatro commits em lugar de 2.000. Essa comparação demonstra o custo de confirmar por linha; **não é uma comparação com o importador antigo, que já tinha lotes, nem uma previsão do HD real**. O benchmark não inclui leitores, verificação ou movimentação.

Na medição isolada dos leitores, 100 mil linhas fictícias de texto curto e lotes de 10 mil produziram as mesmas linhas e checkpoints retomáveis após fechar o arquivo. No Ubuntu/WSL, três medianas deram CSV de 0,502 s para 0,176 s e TXT de 0,475 s para 0,127 s, comparando checkpoint por registro com checkpoint por lote. As chamadas de posição passaram de 100.003 para 12 no CSV e de 100.001 para 11 no TXT. Mede leitores com arquivo pequeno em cache; não mede SQLite, planilhas, o acervo real ou o HD USB. Os testes automatizados conferem as contagens de chamadas e a retomada, sem impor limites de tempo.

Reprodução: `python3 scripts/benchmark_leitores_acervo.py --rows 100000 --batch-size 10000 --repeats 3 --directory /tmp`. O script cria apenas fontes fictícias em uma pasta temporária própria e confere hashes e retomada fora do intervalo medido.

## SALVOS, falhas e consultas

`backup` e `SALVOS` da raiz ficam fora do inventário, inclusive com caixa diferente. A mudança dos arquivos usa o mesmo dispositivo e não sobrescreve destinos. Nomes iguais recebem sufixo determinístico; `fontes.caminho` e `fontes.destino` registram a correspondência. O destino é persistido antes do rename, os diretórios são sincronizados e a conclusão é registrada depois. A retomada reconhece um arquivo já renomeado antes da queda. Somente diretórios originais que estejam vazios são removidos; o backup permanece intacto.

O banco fica em seu nome definitivo durante a carga. O estado está em `configuracao`; `partial` significa que existem fontes com erro ou compactados pendentes. Uma fonte com erro não impede a carga dos demais arquivos. Somente fontes integralmente carregadas podem ir para `SALVOS`, e um memo DBF não é retirado da origem enquanto seu DBF estiver incompleto. Preserve o SQLite, o journal, os arquivos restantes e `SALVOS` ao interromper. Para retomar, repita o comando. Não há exclusão recursiva de fontes.

### Falha nativa durante Excel

Os leitores XLS e XLSX deste importador rodam em processos filhos, com o mesmo Python do comando, recebendo somente caminho da fonte, opções de leitura e checkpoint, sem caminho ou conexão do banco de saída no pedido. Eles enviam registros em JSON com tamanho limitado; não usam pickle. O processo principal confirma os lotes e só considera a planilha completa após a saída limpa do filho. Uma queda nativa, frame incompleto ou código de erro mantém a planilha na origem e registra os detalhes, permitindo continuar as outras fontes. Checkpoints XLS antigos preservam a posição por aba/linha mesmo sem contador de transporte; XLSX preserva seu ordinal. CSV/TXT continuam no leitor direto com checkpoints por lote.

O `faulthandler` fica habilitado no comando e no leitor filho para registrar rastreamentos técnicos em novas quedas. Ele não captura valores das células. As proteções XML existentes continuam obrigatórias. Isolar o leitor contém a falha; não prova a causa de um `Segmentation fault` do Python e não corrige um defeito nativo que aconteça no processo principal. Ler dez registros com sucesso comprova apenas aquele prefixo do arquivo. O ambiente dedicado reduz a influência de extensões opcionais, sem remover pacotes do ambiente anterior.

Quando persistirem falhas nativas no Python 3.14.4, uma alternativa testada é executar com Python 3.14.7 gerenciado em outro ambiente, mantendo o Python do Ubuntu e o ambiente anterior. O [gerenciamento de Python do uv](https://docs.astral.sh/uv/guides/install-python/) fornece essa instalação isolada; os binários são do projeto Astral python-build-standalone. Isso troca o runtime da execução, não demonstra a causa da queda anterior. O SQLite e seus checkpoints são os mesmos.

```bash
PROJETO="$HOME/LeitorDeDados-linux"
FERRAMENTA_UV="$PROJETO/.venv-acervo/bin/uv"

git -C "$PROJETO" pull --ff-only &&
"$PROJETO/.venv-acervo/bin/python" -m pip install 'uv==0.13.13' &&
"$FERRAMENTA_UV" python install --no-bin 3.14.7 &&
"$FERRAMENTA_UV" venv --allow-existing --managed-python --python 3.14.7 --seed "$PROJETO/.venv-acervo-3147" &&
"$PROJETO/.venv-acervo-3147/bin/python" -m pip install -r "$PROJETO/requirements-acervo.txt"
```

Depois execute o mesmo comando de importação com `"$PROJETO/.venv-acervo-3147/bin/python" -X faulthandler`. A instalação `--no-bin` não cria um novo `python3` no PATH. Preserve o banco e o journal para que o próprio SQLite recupere transações interrompidas.

Se houver `SIGSEGV` também nesse ambiente, teste primeiro as planilhas incompletas em outro runtime, antes de reconstruir todo o acervo. [Python 3.12.16](https://www.python.org/downloads/release/python-31216/) pode ser instalado separadamente com o mesmo uv, preservando os ambientes anteriores e o Python do Ubuntu:

```bash
PROJETO="$HOME/LeitorDeDados-linux"
FERRAMENTA_UV="$PROJETO/.venv-acervo/bin/uv"

"$FERRAMENTA_UV" python install --no-bin 3.12.16 &&
"$FERRAMENTA_UV" venv --allow-existing --managed-python --python 3.12.16 --seed "$PROJETO/.venv-acervo-31216" &&
"$PROJETO/.venv-acervo-31216/bin/python" -m pip install -r "$PROJETO/requirements-acervo.txt" &&
"$PROJETO/.venv-acervo-31216/bin/python" -X faulthandler \
  "$PROJETO/scripts/verificar_excel_acervo.py" \
  --database "/mnt/disco/Acervo/Acervo.sqlite"
```

O verificador lê somente os controles do banco e percorre integralmente os XLS/XLSX que ficaram `importando`, a partir do início. Usa o processo filho isolado, conta registros e mostra IDs e códigos técnicos, sem imprimir células ou nomes das fontes. Não insere cadastros nem move arquivos. O heartbeat indica que a operação continua aberta, sem certificar avanço da leitura. Uma planilha só passa após a conclusão completa e saída limpa do filho. Planilhas aprovadas em outro runtime não certificam os CSV/TXT, o SQLite antigo ou o hardware. Uma falha nativa exige investigação; trocar o runtime é um teste, não prova da causa.

Para selecionar fontes pendentes específicas, repita `--source-id`. Exemplo com IDs fictícios:

```bash
"$PROJETO/.venv-acervo-31216/bin/python" -X faulthandler \
  "$PROJETO/scripts/verificar_excel_acervo.py" \
  --database "/mnt/disco/Acervo/Acervo.sqlite" \
  --source-id 1 --source-id 2
```

O resultado terá `scope: selected_pending_excel`; somente os IDs selecionados foram examinados. IDs inexistentes ou que não sejam Excel pendente são recusados antes de abrir fontes. Sem o filtro, o escopo é `pending_excel`.

`child_exit_code: 2` identifica uma exceção tratada pelo filho; `signal_name: SIGSEGV` identifica uma queda nativa. `protocol_error: missing_completion` informa apenas a ausência de conclusão, sem explicar a causa. As exceções tratadas agora incluem `worker_error` com classe, causa conhecida, código de motivo e coordenadas técnicas limitadas. Abas e linhas usam posições a partir de 1; colunas XML seguem a posição do parser. Não são enviados argumentos das exceções, células, nomes das abas ou caminhos privados. JSON inválido, duplicado, fora dos limites ou com campos desconhecidos não é aceito como diagnóstico estruturado.

Erros como `xlsx_unreadable`, falha XML/ZIP ou `xls_diagnostics_present` continuam bloqueando a fonte. O aviso exato de XLS antigo sem modo sob demanda recebe `xls_on_demand_not_supported`; continua bloqueando a conclusão, sem ignorar advertências. Cabeçalhos irregulares do acervo são preservados como linhas posicionais; os códigos antigos `xlsx_header_not_text`/`xlsx_header_invalid` podem aparecer em relatórios anteriores ou no leitor estrito separado. O diagnóstico não substitui caracteres nem aprova uma leitura parcial.

Se o leitor XLSX continuar sofrendo queda nativa, o verificador oferece um teste opcional com `--xml-backend python`. Essa opção retira o acelerador C do ElementTree somente no processo filho fresco, força `LXML=False` e confere que `defusedxml` continua ativo e que os elementos e construtores efetivamente usados são Python. O parser Expat continua nativo. A seleção é recusada se o acelerador já tiver sido carregado ou se a proteção não puder ser confirmada; não desliga o coletor de lixo nem as proteções de entidades e referências externas.

```bash
"$PROJETO/.venv-acervo-31216/bin/python" -X faulthandler \
  "$PROJETO/scripts/verificar_excel_acervo.py" \
  --database "/mnt/disco/Acervo/Acervo.sqlite" \
  --xml-backend python
```

O modo pode ser mais lento. O relatório informa o backend solicitado e o efetivo por fonte; XLS continua com `default`, pois não usa XML. Compare os mesmos arquivos e runtime com o resultado anterior. Uma leitura bem-sucedida nessa rota não identifica a causa de um SIGSEGV nem certifica o banco antigo ou o hardware.

Quando uma queda nativa não aparecer no log do sistema, use `--private-report` em um teste direcionado. O destino deve ficar fora da árvore de entrada e ainda não existir. Exemplo com IDs e caminhos fictícios:

```bash
"$PROJETO/.venv-acervo-31216/bin/python" -X faulthandler \
  "$PROJETO/scripts/verificar_excel_acervo.py" \
  --database "/mnt/disco/Acervo/Acervo.sqlite" \
  --source-id 1 --source-id 2 \
  --xml-backend python \
  --private-report "$HOME/.local/state/leitor-dados/diagnosticos/excel-$(date +%Y%m%d-%H%M%S).json"
```

Essa opção conserva um trecho limitado do diagnóstico do filho em um novo arquivo privado, sem alterar o banco ou as fontes. O trecho inicial também é preservado porque o [faulthandler do Python](https://docs.python.org/3.12/library/faulthandler.html) coloca os frames mais recentes primeiro. O relatório privado pode conter caminhos locais e mensagens de bibliotecas; mantenha-o fora do repositório público. Para compartilhar o resultado, prefira o resumo técnico emitido no terminal, que não imprime o stderr completo. O teste pode continuar retornando código 1 quando uma fonte falha: a existência do relatório não significa aprovação.

Se a leitura continuar sofrendo queda nativa, uma execução direcionada pode habilitar os [hooks de depuração de memória do Python](https://docs.python.org/3.12/c-api/memory.html#debug-hooks-on-the-python-memory-allocators), mantendo o mesmo runtime, parser e coleta de lixo:

```bash
env PYTHONMALLOC=debug PYTHONTRACEMALLOC=5 \
  "$PROJETO/.venv-acervo-31216/bin/python" -X faulthandler \
  "$PROJETO/scripts/verificar_excel_acervo.py" \
  --database "/mnt/disco/Acervo/Acervo.sqlite" \
  --source-id 2 \
  --xml-backend python \
  --private-report "$HOME/.local/state/leitor-dados/diagnosticos/excel-memoria-$(date +%Y%m%d-%H%M%S).json"
```

As variáveis são herdadas pelo filho. Essa rota pode consumir mais memória e tempo; use-a para diagnóstico de uma fonte, sem iniciar uma carga completa. `allocator_findings`, quando presente, contém somente códigos fixos classificados a partir das mensagens conhecidas de falha do alocador; o dump bruto, que pode conter bytes do conteúdo, continua privado. Ausência desses códigos ou uma aprovação isolada não certifica a memória, o runtime nem o banco. O teste não repara a fonte ou o SQLite antigo.

O importador também aceita `--xml-backend python` para criar um banco usando a rota testada. O modo fica registrado em `configuracao.xml_backend`; toda retomada deve usar o mesmo valor. Um banco antigo sem essa chave equivale a `default`, sem migração automática. Mudar o backend de qualquer saída existente é recusado antes de carregar ou mover fontes; escolha uma saída nova para uma reconstrução.

### Conferência de integridade com falha

Uma falha de `quick_check` bloqueia as movimentações. O importador grava as mensagens e códigos em um relatório novo dentro de `backup/diagnostico-acervo`, além de exibi-los no evento `database_integrity_failed`. A leitura do resultado é incremental, e o primeiro erro já interrompe a aprovação. Falha ao gravar o relatório não apaga a evidência original. Versões anteriores exibiam somente a mensagem genérica, descartando os detalhes retornados pelo SQLite.

Com o importador parado, comece pelo diagnóstico **somente dos controles**:

```bash
PROJETO="$HOME/LeitorDeDados-linux"
git -C "$PROJETO" pull --ff-only &&
"$PROJETO/.venv-acervo-3147/bin/python" -X faulthandler \
  "$PROJETO/scripts/diagnosticar_acervo.py" \
  --database "/run/media/rodrigo/12TB/Personas/Personas.sqlite" \
  --check metadata
```

Esse comando examina cabeçalho, versões, contadores e as tabelas pequenas `configuracao`, `fontes` e `lotes`. Não conta nem verifica todos os registros. O resultado `metadata_checked` significa somente que esses controles passaram; não certifica a tabela `registros` nem o arquivo inteiro. O relatório inclui `scope: metadata_only` para explicitar esse limite.

O diagnóstico usa conexão somente leitura e não recupera, repara ou altera o banco. Se houver journal/WAL/SHM ou cabeçalho WAL, registra os metadados e recusa a inspeção SQL, evitando criar ou modificar sidecars. Os relatórios JSON ficam em novos arquivos, sem sobrescrever fontes ou relatórios anteriores. Caminhos e identificadores do esquema devem permanecer junto do acervo privado.

A opção explícita `--check full --max-errors 1` repete a verificação do banco; pode demorar e deve ser usada quando a análise exigir. `max-errors` limita a quantidade de erros, não o tempo ou as páginas lidas. A [documentação SQLite](https://www.sqlite.org/pragma.html#pragma_integrity_check) também explica que a verificação por tabela não detecta todos os problemas de uso de páginas entre árvores. Não ignore uma falha para liberar `SALVOS`: primeiro identifique o resultado exato e preserve o banco, seus sidecars e as fontes.

### Reconstrução a partir das fontes preservadas

Antes de iniciar um banco separado, confira a disponibilidade dos originais usando somente os controles do banco antigo:

```bash
"$PROJETO/.venv-acervo-31216/bin/python" \
  "$PROJETO/scripts/conferir_fontes_acervo.py" \
  --database "/mnt/disco/Acervo/Acervo.sqlite"
```

O resultado `ready_for_fresh_rebuild` exige que todas as fontes registradas estejam nos caminhos originais com as assinaturas esperadas. Fontes ausentes/alteradas ou em `movendo`/`movido` exigem conciliação; `SALVOS` continua excluído da reconstrução. O teste não lê conteúdos nem certifica sua codificação ou o SQLite inteiro. Seu escopo é `tracked_source_availability`; não compara arquivos por hash de conteúdo nem elimina ocorrências repetidas.

Para diagnosticar CSV/TXT incompletos, `verificar_textos_acervo.py --database CAMINHO` relê apenas uma janela após o checkpoint, limitada por padrão a 100.001 registros ou 128 MiB de payload. Use o mesmo Python que gravou esses cookies; para checkpoints da carga feita em 3.14.7, use `.venv-acervo-3147/bin/python`. A codificação e o estado do decoder persistidos são reutilizados, sem alterá-los. A saída contém IDs, contadores, codec selecionado, erro classificado e no máximo quatro bytes problemáticos em hexadecimal. Posições de decodificação são relativas ao buffer, nunca anunciadas como posições absolutas do arquivo. `window_checked` não certifica o restante da fonte. Nenhum registro/checkpoint é gravado. Um decoder alternativo deve ser avaliado desde o início e aplicado em banco novo, preservando a origem.

Quando houver corrupção confirmada e os arquivos originais continuarem disponíveis, `--database` permite criar um banco separado, relendo as fontes e gerando novos IDs e checkpoints. O diretório alternativo deve existir e ficar fora da árvore de entrada. O banco canônico `<pasta>/<pasta>.sqlite` e seus arquivos `-journal`, `-wal` e `-shm` são sempre excluídos do inventário; não são abertos nem importados como fontes ao usar uma saída externa.

Exemplo com caminhos fictícios:

```bash
PROJETO="$HOME/LeitorDeDados-linux"
mkdir -p -- "/mnt/disco/Acervo-reconstruido" &&
"$PROJETO/.venv-acervo-31216/bin/python" -X faulthandler \
  "$PROJETO/scripts/importar_acervo.py" \
  --folder "/mnt/disco/Acervo" \
  --database "/mnt/disco/Acervo-reconstruido/Acervo.sqlite" \
  --encoding auto \
  --xml-backend python \
  --cache-mib 4096 \
  --batch-size 100000 \
  --batch-mib 64 \
  --manter-fontes
```

`--manter-fontes` preserva todos os arquivos na posição atual, inclusive após a conferência do novo banco. Para retomar, repita o comando completo com o mesmo `--database`. A reserva da origem e outra no diretório da saída impedem importadores simultâneos usando essas pastas. Após validar o novo resultado e resolver as fontes incompletas, o mesmo comando sem `--manter-fontes` permite guardar os arquivos carregados em `SALVOS`, na pasta original.

`backup` e `SALVOS` continuam excluídos da leitura. Confira antes se os arquivos necessários ainda estão na árvore de entrada; fontes já guardadas em `SALVOS` não serão relidas automaticamente. Uma saída existente de outro acervo é recusada. Reconstruir exige espaço para ambos os bancos e não identifica nem elimina a causa da corrupção. Verifique as mensagens do sistema e as condições do armazenamento. A [recuperação heurística do SQLite](https://www.sqlite.org/recovery.html) pode perder ou alterar registros; esta opção usa os arquivos de origem, preservando o banco anterior.

Exemplos no SQLite em modo somente leitura:

```bash
sqlite3 -readonly -header -column "/run/media/rodrigo/12TB/Personas/Personas.sqlite" \
  "SELECT id, fonte_id, tabela_origem, tipo, dados FROM registros ORDER BY id LIMIT 10;"
```

```sql
SELECT id, caminho, formato, estado, linhas, destino FROM fontes ORDER BY id;
SELECT valor FROM configuracao WHERE chave='estado';
SELECT valor FROM configuracao WHERE chave='relatorio';
SELECT id, dados FROM registros WHERE id BETWEEN 1000 AND 1010 ORDER BY id;
```

`registros` contém `id`, `fonte_id`, `ordem`, `tabela_origem`, `tipo`, `dados` e `conteudo`. `fontes` guarda o inventário, contadores e checkpoint; `lotes` guarda os intervalos de IDs confirmados. Campos dentro de JSON não têm índice de busca automático. Pesquisa por CPF/endereço em todo o acervo deve ter índices preparados conforme os campos reais, depois da carga; buscas por ID usam a chave primária.

Para consultar uma fonte sem varrer todo o banco, use seus intervalos de lotes:

```sql
SELECT r.id, r.dados, r.conteudo
FROM lotes AS l JOIN registros AS r
  ON r.id BETWEEN l.primeiro_id AND l.ultimo_id
WHERE l.fonte_id = 1
ORDER BY r.id;
```

O espaço ocupado inclui os arquivos preservados e o banco novo. O importador identifica alterações pelo tamanho, dispositivo/inode e data durante a leitura; não é uma verificação criptográfica contra modificações deliberadas que forjem esses metadados. Trabalhe com fontes estáticas e acesso exclusivo durante o processo. O banco e `SALVOS` pertencem ao acervo privado; o pacote público contém somente código e exemplos fictícios.
