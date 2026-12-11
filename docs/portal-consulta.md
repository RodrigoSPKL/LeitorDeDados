# Portal de consulta da base unificada

O portal abre a base final `DF_Unificada.sqlite` no Linux e oferece pesquisa por documento, nome, telefone e endereço, com resultados agrupados por documento. A interface tem filtros combináveis, detalhes por pessoa e exportação em Excel ou PDF. Não exige Docker e não publica os registros em um site externo.

O mesmo servidor também oferece as APIs de pessoas e análise de fontes para clientes HTTP. Para usar sem navegador, veja [APIs no Insomnia](api-insomnia.md) e a [coleção importável](../config/portal-insomnia.example.json). A integração usa sua própria chave `portal-api.key` no cabeçalho `X-API-Key`, além de uma sessão própria do cliente. O navegador usa apenas a camada web `/web/portal/...`, com sua sessão assinada; as chamadas à API privada e aos bancos ficam no backend.

```mermaid
flowchart LR
    Browser[Navegador] --> Web[Backend web com sessão]
    Insomnia[Insomnia] --> Gateway[Gateway com chave de integração e sessão]
    Web --> Private[API privada ASGI no mesmo processo]
    Gateway --> Private
    Private --> SQLite[Bancos e índices SQLite]
```

O processo continua usando uma única porta, normalmente 8080. Endereços das chamadas web são visíveis no navegador; os controles de acesso e as credenciais de integração ficam no servidor. Ao atualizar para essa separação, entre novamente no site, reimporte a coleção do Insomnia e use a nova chave `portal-api.key` para a integração. A chave antiga `portal.key` permanece sendo a do site. A atualização não exige refazer os índices.

O portal usa dois arquivos no HD:

- `DF_Unificada.sqlite`: a base final já criada, preservada e aberta somente para leitura.
- `DF_Pesquisa.sqlite`: um índice separado para localizar as pessoas e seus registros sem varrer a tabela inteira em cada pesquisa.

## Analisar o acervo por fonte_id

A aba **Analisar fontes** abre os bancos produzidos por `importar_acervo.py`, com as tabelas `fontes`, `lotes` e `registros`. É independente da pesquisa agrupada por documento: não exige construir um índice de pessoas nem reler centenas de milhões de registros antes de abrir a tela.

Para abrir somente essa visão, execute no Linux:

```bash
PROJETO="$HOME/LeitorDeDados-linux"

git -C "$PROJETO" pull --ff-only &&
"$PROJETO/.venv-acervo-31216/bin/python" -m pip install -r "$PROJETO/requirements-portal.txt" &&
"$PROJETO/.venv-acervo-31216/bin/python" "$PROJETO/scripts/servir_portal.py" \
  --acervo-database "/run/media/rodrigo/12TB/Personas-reconstruida/Personas.sqlite" \
  --acervo-only \
  --port 8080
```

O serviço abre em **http://127.0.0.1:8080/** no próprio Linux. A chave de acesso permanece no arquivo privado `$HOME/.config/leitor-dados/portal.key`; o servidor informa seu caminho. Use `cat "$HOME/.config/leitor-dados/portal.key"` no Linux para entrar na tela. A chave não é gravada no navegador. Para manter o servidor após sair do SSH, execute-o na sessão `tmux` descrita abaixo. Se já houver um portal nessa porta, encerre o servidor anterior no terminal dele e inicie o comando atualizado.

Para manter também a pesquisa e as exportações de pessoas, use o comando anterior de `servir_portal.py` com `--database` e `--index`, acrescente `--acervo-database CAMINHO` e omita `--acervo-only`. A configuração equivalente da aplicação é `PORTAL_ACERVO_DATABASE`. Todos os endpoints de análise exigem sessão autenticada; a API de integração também exige sua chave própria. A resposta pública de status da camada web informa somente se essa visão está configurada.

As duas abas têm disponibilidade independente. O indicador do rodapé acompanha a aba selecionada. Se a pesquisa de pessoas estiver indisponível, consulte `curl -sS http://127.0.0.1:8080/web/portal/status` no Linux: `missing` significa que o servidor não encontrou o arquivo passado em `--index`; `indexing`, que há uma preparação parcial; `disabled`, que a pesquisa de pessoas não foi habilitada. O índice do acervo não substitui `DF_Pesquisa.sqlite`. Para um índice de pessoas ausente, execute a preparação descrita na seção 2 e atualize a página após a conclusão.

Na tela, procure a fonte pelo nome do arquivo ou pelo ID, selecione-a e navegue pelas páginas de registros. O campo de ID inicial permite tentar um trecho posterior quando uma página estiver indisponível. Cada registro mostra ID, ordem na fonte, tabela de origem, tipo e uma prévia dos campos ou texto. A prévia tem limite de 8.192 caracteres; anexos binários mostram apenas o tamanho, sem carregar ou executar seu conteúdo. Arquivos, SQL e HTML armazenados são exibidos como texto.

Em registros que contenham apenas o campo `texto`, o servidor oculta o texto vazio e os títulos completos `Legal Entity Data - Basic` e `01 - Dados de Pessoa Física - Básico`, desconsiderando espaços nas extremidades dos títulos. Também oculta linhas compostas apenas por espaços e três ou mais travessões `—` ou pontos médios `·`. Esses registros não entram nas respostas de navegação, busca por fonte ou busca global. O filtro considera o texto completo, inclusive além da prévia; o navegador mantém uma proteção adicional para prévias completas. Não altera o banco, os IDs, os contadores da importação ou a posição de continuação. Texto composto só por espaços, objetos com outros campos, conteúdo binário e linhas com outros valores continuam visíveis.

Fontes binárias com um único bloco confirmado, como `{"bloco":1,"bytes":3751}`, também são ocultadas da lista e das consultas. O servidor confere formato, tipo, ordem, JSON e tamanho do BLOB; fontes tabulares, com vários blocos ou classificação incerta são preservadas. Para retirar esses registros e as linhas de texto ocultadas do arquivo usado em consulta, execute a [limpeza física do acervo](limpeza-acervo.md), que cria uma nova base verificada e reconstrói seus controles.

Depois de selecionar uma fonte, use **Buscar nesta base** para procurar um valor no conteúdo textual dos seus registros. O campo aceita até 256 caracteres e procura literalmente no texto JSON completo armazenado, incluindo nomes dos campos e valores, sem distinguir maiúsculas e minúsculas. Não usa expressões regulares nem pesquisa os bytes dos anexos, IDs ou metadados da fonte. A busca pode encontrar texto além dos 8.192 caracteres da prévia; nesse caso o resultado continua indicando a limitação da prévia.

A busca por fonte percorre somente os intervalos de IDs da fonte selecionada. Cada solicitação examina até 2.000 registros, 16 MiB de texto UTF-8 ou 64 intervalos, com limite cooperativo de tempo. Um único registro grande pode ultrapassar o orçamento de texto antes do encerramento da página, respeitando o limite SQLite de tamanho. Se o valor não aparecer no trecho examinado e ainda houver dados, a tela oferece **Continuar busca**; isso não significa que a fonte inteira foi pesquisada. Trocar a busca reinicia seus trechos; a continuação usa o último ID examinado, incluindo os registros ocultos e os que não corresponderam ao texto. Limpar a busca retorna à navegação normal. Nenhum índice ou arquivo do acervo é criado ou alterado.

### Busca global em todas as fontes

O campo **Buscar em todas as fontes** pesquisa o texto completo armazenado em `registros.dados`, sem exigir a seleção de um `fonte_id`. Cada resultado identifica seu arquivo e fonte. As mesmas regras de texto literal, maiúsculas/minúsculas, acentos e ocultação da busca por fonte se aplicam. A busca inclui chaves e valores do JSON; não interpreta sinônimos, não junta pessoas e não pesquisa os bytes dos anexos binários. As funções de agrupamento por documento e exportação da aba de pessoas continuam separadas.

A busca global padrão agora usa um índice FTS5 separado, preparado uma vez. CPF e telefone com nove ou mais dígitos consecutivos usam termos numéricos seletivos; os demais textos usam trigramas. O servidor encontra candidatos e confere o texto completo desses IDs no original, sem percorrer os 503 milhões a cada consulta. A busca indexada exige três caracteres. Veja os comandos de preparação, retomada e reinício em [Busca indexada do acervo](busca-acervo-indexada.md).

O navegador solicita as próximas janelas de candidatos automaticamente até reunir até 25 resultados ou terminar os candidatos disponíveis. Cada janela confere no máximo 500 candidatos, com prazo cooperativo de cinco segundos. É possível pausar e retomar. Os metadados técnicos do índice ficam na API autenticada e nos logs: enquanto ele está em preparação ou tem intervalos não indexados, a ausência de um resultado não garante ausência em todo o acervo. As regras de ocultação são aplicadas na preparação e novamente na leitura dos resultados.

O índice padrão chama-se `NOME_Pesquisa.sqlite` ao lado do banco; `--acervo-index CAMINHO` ou `PORTAL_ACERVO_INDEX` permite outro destino. Sem índice válido, o portal orienta sua preparação e não inicia a varredura lenta. O índice pode crescer enquanto é consultado, sem reiniciar o portal a cada lote. Fechar a página ou pausar impede novas janelas; uma solicitação que já chegou ao servidor pode continuar até seu limite cooperativo. A espera física pelo disco pode ultrapassar o prazo.

A opção explícita `--acervo-scan`, incompatível com `--acervo-index`, mantém o modo anterior para uso deliberado. Nesse modo cada janela lê até 20.000 registros, 16 MiB de texto ou 64 intervalos e uma busca pode demorar horas no HD. Corrupção SQLite em um lote global validado deixa o restante daquele intervalo não lido, sempre com aviso. O modo indexado registra seus próprios intervalos não indexados e mantém o aviso de cobertura parcial mesmo quando uma consulta não retorna candidatos.

O total e as contagens por fonte vêm dos controles da importação. Incluem repetições, linhas de texto e blocos binários; não são contagens de pessoas nem garantia de que todas as páginas continuam legíveis. A visão aceita bancos que não passaram na verificação global para permitir analisar as partes acessíveis, com aviso explícito. Erros de leitura são mostrados sem imprimir SQL, conteúdo privado do erro ou caminhos completos do servidor. Não repara, recupera, altera ou elimina dados.

Na navegação por fonte, a paginação usa os intervalos de IDs em `lotes` e a chave primária de `registros`, sem `OFFSET`, `COUNT(*)` da tabela de registros ou criação de índice no original. Cada página tem no máximo 50 registros e lê até 64 intervalos. O limite de tempo da consulta é cooperativo; não interrompe uma espera do sistema operacional por disco. Uma página com orçamento de intervalos esgotado oferece continuação, sem anunciar que os registros acabaram. O banco original deve estar estático, fechado para escrita e sem journal/WAL/SHM: se mudar entre páginas, o servidor recusa novas leituras até ser reiniciado com o arquivo correto. Os arquivos WAL do índice separado são permitidos e devem ser preservados.

Para acessar a partir do Windows, abra o túnel em outro PowerShell, usando o IP atual do Linux:

```powershell
ssh -a -x -o ControlPath=none -o ExitOnForwardFailure=yes -N -L 127.0.0.1:18080:127.0.0.1:8080 rodrigo@192.168.15.16
```

Deixe esse terminal aberto e acesse **http://127.0.0.1:18080/** no Windows. O comando usa encaminhamento local explícito; `ClearAllForwardings=yes` impediria esse túnel. Os registros continuam no Linux.

## 1. Atualizar e instalar

Execute no Linux:

```bash
PROJETO="$HOME/LeitorDeDados-linux"
PASTA="/run/media/rodrigo/12TB/DF"

git -C "$PROJETO" pull --ff-only &&
"$PROJETO/.venv/bin/python" -m pip install -r "$PROJETO/requirements-portal.txt"
```

Os comandos usam o ambiente virtual já existente do projeto. Se a pasta `.venv` ainda não existir, crie-a com `python3 -m venv "$PROJETO/.venv"` e repita a instalação. O Ubuntu precisa do pacote `python3-venv` para criar esse ambiente.

Para manter a preparação e o servidor ativos depois de desconectar o SSH, use `tmux`. Se necessário, instale com `sudo apt-get install -y tmux`. Abra uma sessão:

```bash
tmux new -s portal
```

Os próximos comandos devem ser executados dentro dessa sessão. Para sair dela mantendo os processos ativos, pressione `Ctrl+B`, solte e pressione `D`. Para voltar: `tmux attach -t portal`.

## 2. Preparar a pesquisa uma vez

Na sessão `tmux`, defina novamente os caminhos e prepare o índice:

```bash
PROJETO="$HOME/LeitorDeDados-linux"
PASTA="/run/media/rodrigo/12TB/DF"

df -h "$PASTA"

"$PROJETO/.venv/bin/python" "$PROJETO/scripts/indexar_portal.py" \
  --database "$PASTA/DF_Unificada.sqlite" \
  --output "$PASTA/DF_Pesquisa.sqlite" \
  --cache-mib 1024 \
  --batch-size 10000
```

A preparação lê a base unificada em uma passagem. Para a base desta implantação, isso envolve cerca de 87 milhões de linhas. Ela usa os IDs dos registros de origem para eliminar as repetições produzidas pelas combinações de auxílio, telefone e endereço. Cada documento recebe uma entrada de pesquisa com seus fatos associados; isso não reduz os registros originais da base unificada.

É necessário espaço adicional para o índice e os arquivos temporários. A duração depende do HD, do cache e do volume de texto; os testes pequenos não fornecem uma estimativa confiável para esse disco.

Espere aparecer `"stage": "complete"` no terminal da preparação. Se houver interrupção, preserve os arquivos `.parcial`, a área de trabalho e os journals; repita o mesmo comando para retomar os lotes já confirmados. Uma execução concluída com as mesmas fontes não precisa refazer toda a preparação. Não altere ou substitua a base unificada durante esse processo.

## 3. Abrir o servidor

Depois de concluir o índice, execute:

```bash
PROJETO="$HOME/LeitorDeDados-linux"
PASTA="/run/media/rodrigo/12TB/DF"

"$PROJETO/.venv/bin/python" "$PROJETO/scripts/servir_portal.py" \
  --database "$PASTA/DF_Unificada.sqlite" \
  --index "$PASTA/DF_Pesquisa.sqlite" \
  --host 127.0.0.1 \
  --port 8080
```

Mantenha esse processo aberto. No navegador do próprio Ubuntu, acesse **http://127.0.0.1:8080/**.

Na primeira execução, o servidor cria uma chave na pasta pessoal do Linux, com acesso restrito ao usuário. Em outro terminal do Linux, veja a chave:

```bash
cat "$HOME/.config/leitor-dados/portal.key"
```

Cole a chave na tela de acesso do portal. Não a coloque em URLs, comandos compartilhados ou no GitHub. A sessão dura até oito horas e usa um cookie `HttpOnly`; a chave não é guardada no armazenamento do navegador. Ao reiniciar o servidor, é necessário entrar novamente.

## 4. Acessar pelo Windows com túnel SSH

O servidor permanece em `127.0.0.1` no Ubuntu. No PowerShell do Windows, abra o túnel:

```powershell
ssh -a -x -o ClearAllForwardings=no -o ForwardAgent=no -o ForwardX11=no -o ExitOnForwardFailure=yes -N -L 127.0.0.1:8080:127.0.0.1:8080 rodrigo@192.168.15.16
```

O IP acima é o último endereço usado no projeto. Se mudou, confira no Ubuntu com `ip -br address` e substitua apenas `192.168.15.16`. Confirme a identidade do servidor antes de aceitar uma chave SSH desconhecida.

O terminal do túnel fica ocupado, sem abrir um shell remoto. Deixe-o aberto e acesse **http://127.0.0.1:8080/** no navegador do Windows. Use a mesma chave de acesso do portal.

`ClearAllForwardings=no` permite o encaminhamento local solicitado. Agente SSH e X11 continuam desativados. Se a porta 8080 do Windows já estiver ocupada, use `-L 127.0.0.1:8081:127.0.0.1:8080` e abra `http://127.0.0.1:8081/`.

Fechar o túnel com `Ctrl+C` encerra o acesso pelo Windows. O servidor e a preparação continuam no Linux se estiverem preservados pela sessão `tmux`.

## Pesquisar e interpretar os resultados

Use a busca principal para procurar termos gerais ou abra os filtros de documento, nome, telefone, CEP, UF, cidade, bairro e endereço. A pesquisa ignora diferenças entre maiúsculas/minúsculas e acentos e aceita o início das palavras: `brasi`, por exemplo, pode localizar `Brasília`.

As abreviações de endereço conhecidas são expandidas na busca geral e nos campos de bairro/endereço: `qd` e `qdr` correspondem a `quadra`; `cj` e `conj`, a `conjunto`; `av`, a `avenida`; `r`, a `rua`; `st`, a `setor`. Também são reconhecidos termos como `lt`, `bl`, `apt` e `apto`. Uma consulta como `qd 12 cj 3` procura esses termos; não é necessário escrever SQL nem usar `*`. Abreviações desconhecidas, erros de digitação e apelidos de lugares não são interpretados automaticamente.

Em geral, use pelo menos duas letras por termo ou três dígitos em documento, telefone e CEP. Números curtos de quadra ou conjunto podem ser usados junto dos termos de endereço. Nos filtros numéricos, pontuação é desconsiderada para a pesquisa, preservando o identificador original no resultado. Digitar um documento completo restringe mais a busca; o começo do número pode localizar vários documentos. A UF usa as duas letras completas.

Os resultados são agrupados pelo documento original exato, que continua sendo texto com seus zeros iniciais. CPF/CNPJ não é validado pela interface; documentos escritos de formas diferentes na origem continuam sendo grupos diferentes, embora possam ser localizados pela mesma sequência de dígitos.

Os filtros se combinam por pessoa. Um nome pode vir do auxílio, um telefone de outro registro e o endereço de outra origem. Até mesmo cidade e bairro podem corresponder a endereços diferentes da mesma pessoa. Isso significa que a pessoa possui fatos que atendem aos termos; não comprova que todos descrevem o mesmo endereço nem a residência atual.

O nome vem dos registros de auxílio e pode não estar disponível para documentos presentes apenas nos contatos. A lista mostra um resumo; abra os detalhes para ver mais telefones, endereços, campos e contagens. Valores de `WhatsApp`, bloqueio e outras flags são os valores das fontes, sem verificação de situação atual.

Pesquisas muito amplas podem atingir o tempo ou o limite de memória da consulta. Acrescente documento, cidade, telefone ou outros termos para refinar. A paginação mantém os filtros da busca; ao alterá-los, inicie uma nova pesquisa.

## Exportar Excel ou PDF

O botão de exportação aplica os filtros atuais e exporta as primeiras pessoas encontradas até o limite escolhido, na ordem da pesquisa. A exportação não depende apenas da página visível e não significa que todos os resultados possíveis foram incluídos.

- **Excel:** até 10.000 pessoas, com até 100 fatos de cada origem por pessoa. As abas `Pessoas`, `Telefones`, `Enderecos`, `Auxilios` e `Resumo` preservam campos e identificadores textuais. Outros campos disponíveis ficam em JSON. Textos acima do limite de uma célula são divididos na aba `TextosLongos`, com referência e partes para reconstrução. Há também limites de tamanho e de quantidade total de fatos; refine os filtros se a exportação for recusada.
- **PDF:** até 500 pessoas, com até 10 fatos de cada origem por pessoa. O relatório tem filtros, documentos, blocos de detalhes e números de página. Contagens e avisos indicam os detalhes limitados; textos extensos podem ser resumidos para caber no relatório. Use o Excel para mais detalhes do recorte.

As contagens de origem podem ser maiores que a quantidade de fatos incluídos. Os arquivos sinalizam essa limitação. Datas, valores, coordenadas e flags permanecem conforme os registros disponíveis; a exportação não atualiza nem completa informações ausentes.

## Arquivos, privacidade e cópia para outro computador

As consultas usam requisições `POST`: os filtros não são incluídos na URL. O servidor desativa o log de acesso padrão, exige a chave e não carrega bibliotecas ou serviços externos no navegador. Os arquivos de dados e a chave são locais e não fazem parte do repositório público.

Mantenha o servidor em `127.0.0.1` e use o túnel para acesso de outro computador. Para manter o portal disponível, é o Linux que precisa continuar ligado, com o HD montado e o processo do servidor ativo.

O índice `DF_Pesquisa.sqlite` guarda dados de consulta e também deve ser tratado como privado. Ele não substitui o backup da base: o portal exige a presença da `DF_Unificada.sqlite` correspondente, sem alterações. Mudanças no tamanho ou na data do arquivo invalidam o índice. Uma remontagem ou cópia que preserve tamanho e data pode ser reconhecida após uma conferência adicional do formato, dos contadores e dos metadados da base, sem reconstruir toda a pesquisa. Essa conferência não é um checksum completo do arquivo.

Para levar o portal para outro computador ou outro disco, copie a base final e o índice preservando as datas, por exemplo com `cp -p`, e instale o projeto. Se as verificações não reconhecerem a cópia, prepare um novo índice no destino, usando outro nome caso já exista um arquivo incompatível. Copiar somente o índice não basta. A retomada de uma preparação parcial continua exigindo exatamente a origem usada quando o trabalho começou.
