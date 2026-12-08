# Extrair arquivos recursivamente e reunir os resultados na raiz

`scripts/extrair_achatar.py` prepara uma pasta de dados que contém arquivos compactados e subpastas. Ele extrai os compactados encontrados, continua pelos compactados que aparecerem dentro das extrações e reúne os arquivos finais na pasta inicial. Os arquivos compactados originais são guardados em `backup`.

Este fluxo não importa registros para SQLite. O código do projeto deve continuar separado da pasta dos dados.

## Executar no Linux

Atualize o projeto e instale os descompactadores:

```bash
PROJETO="$HOME/LeitorDeDados-linux"

git -C "$PROJETO" pull --ff-only &&
sudo apt-get install -y unar unrar 7zip
```

O pacote `unar` fornece o `lsar`, usado para conferir os RARs; a extração usa `unrar`. Arquivos 7z usam `7zz` ou `7z`, conforme a ferramenta disponível. ZIP e TAR também são atendidos pelo fluxo.

Para manter o trabalho ativo depois de desconectar o SSH, abra uma sessão `tmux` antes de iniciar. Se necessário, instale-a com `sudo apt-get install -y tmux`:

```bash
tmux new -s personas
```

Dentro da sessão, execute:

```bash
PROJETO="$HOME/LeitorDeDados-linux"
PASTA="/run/media/rodrigo/12TB/Personas"

df -h "$PASTA"

python3 "$PROJETO/scripts/extrair_achatar.py" \
  --folder "$PASTA" \
  --max-depth 32 \
  --batch-files 128
```

O caminho acima é a pasta inicial de onde todos os resultados serão reunidos. Use-o mesmo quando o terminal estiver em outra pasta. Para se desconectar do `tmux` mantendo a execução, pressione `Ctrl+B`, solte e pressione `D`. Para voltar: `tmux attach -t personas`.

## Resultado esperado

Após uma execução concluída, a raiz de `Personas` contém os arquivos finais e somente uma pasta: `backup`. Por exemplo:

```text
antes:
Personas/
  lote.zip
  outra-pasta/
    registros.csv

conteúdo de lote.zip:
  pasta-x/
    pasta-y/
      contatos.7z

conteúdo de contatos.7z:
  dados/
    telefones.csv

depois:
Personas/
  registros.csv
  telefones.csv
  backup/
    ... compactados originais e controle da execução ...
```

O programa conserva os compactados de todos os níveis, incluindo o `contatos.7z` que estava dentro do ZIP. Um conjunto dividido em partes é tratado como um conjunto: as partes identificadas precisam estar presentes e são guardadas juntas, com seus nomes preservados. A simples presença de uma parte com número alto não significa que ela seja um arquivo independente.

Planilhas XLSX e outros documentos que usam ZIP internamente permanecem como arquivos finais inteiros. Eles não são desmontados em XML. Esse comando reúne os arquivos; a importação dos registros para o banco é uma etapa separada.

Na inspeção de um compactado comum, a assinatura binária conhecida tem prioridade sobre a extensão. Um 7z chamado `lote.zip`, por exemplo, usa 7-Zip com o formato `7z` explícito, tanto na listagem como na extração. Não é preciso renomear o original: nome, volumes e identidade no checkpoint são preservados, inclusive na retomada. A leitura inicial da assinatura é limitada a 512 bytes e ocorre na inspeção, mantendo a descoberta rápida. Famílias de volumes divididos continuam com seu agrupamento próprio, e os invólucros TAR comprimidos (`.tar.gz`, `.tar.bz2`, `.tar.xz` e equivalentes) mantêm o leitor TAR quando a assinatura externa corresponde ao compressor. Documentos finais como XLSX continuam excluídos. Reconhecer a assinatura não dispensa as verificações de membros, caminhos, CRC e saída completa.

As pastas intermediárias só são removidas quando estão vazias. Arquivos normais já existentes na raiz continuam presentes. Quando arquivos de pastas diferentes têm o mesmo nome, um sufixo determinístico derivado do SHA-256 do caminho lógico de origem evita sobrescrever o arquivo anterior; a correspondência fica registrada no controle da operação. Arquivos com conteúdo igual também são preservados: esse fluxo não deduplica os dados por conteúdo. Não é necessário renomear manualmente para `(2)`, `(3)` ou substituir arquivos.

O controle da operação fica em `backup/extrair-achatar/`:

| Caminho relativo | Conteúdo |
| --- | --- |
| `estado.sqlite` | Registro persistente das etapas, arquivos e destinos usados para retomar |
| `relatorio.json` | Último relatório da operação |
| `compactados/ID/` | Compactados originais; volumes de um mesmo conjunto ficam juntos |
| `logs/ID.log` | Saída do descompactador para aquele conjunto |
| `logs/ID.listing.log` | Listagem técnica e diagnóstico da inspeção, inclusive quando ela falha antes de criar um trabalho |
| `pendentes/ID/` | Área de trabalho de um conjunto ainda em processamento |
| `tentativas/` | Extrações interrompidas preservadas para diagnóstico |
| `lock` | Reserva do sistema operacional, liberada quando o processo termina |

## Conferência, falhas e retomada

A extração acontece em uma área de trabalho separada. Os membros e os arquivos extraídos são conferidos, os compactados aninhados são processados e os arquivos finais são publicados antes de guardar o conjunto original em `backup`. O programa não executa os arquivos encontrados dentro dos compactados. O conteúdo já guardado em `backup` fica fora da descoberta de novas entradas.

É necessário espaço livre para o conteúdo descompactado e para a área de trabalho. Mover os compactados para `backup` não reduz o espaço ocupado por eles. O tamanho declarado pelo compactado ajuda na conferência inicial, mas não reserva espaço no disco.

Arquivos corrompidos, protegidos por senha ou com partes ausentes podem impedir a conclusão. Nesses casos, o compactado de origem permanece disponível e o trabalho parcial é preservado para diagnóstico. A regra de deixar apenas arquivos e `backup` na raiz vale para a execução concluída; uma falha pode deixar a organização incompleta, com as subpastas que ainda contêm originais.

Se interromper a execução, mantenha o conteúdo de `backup`, os registros de controle e as extrações pendentes. Repita o mesmo comando para retomar: o estado persistido identifica os arquivos já publicados e evita criar novas cópias ou novos sufixos a cada tentativa. Não apague pastas parciais, o `estado.sqlite` ou volumes enquanto o programa estiver trabalhando, nem execute duas cópias para a mesma pasta.

Os movimentos são registrados em lotes de até 128 arquivos por padrão, com os destinos persistidos antes de mover qualquer item e com sincronização antes de confirmar a conclusão. Isso reduz as confirmações e as enumerações repetidas. O progresso no terminal mostra resumos por lote; `--verbose-files` permite exibir cada movimentação quando precisar diagnosticar um caso específico. A versão otimizada lê os registros de progresso já existentes. Se a versão anterior estiver rodando, interrompa-a com `Ctrl+C` e espere o prompt voltar antes de atualizar o código e executar novamente. Uma extração que não havia terminado pode precisar ser refeita; arquivos já confirmados são aproveitados. Os detalhes e as medições estão no [manual de otimização](otimizacao-extracao.md).

Para ver o relatório depois da execução:

```bash
cat "/run/media/rodrigo/12TB/Personas/backup/extrair-achatar/relatorio.json"
```

Quando um log for indicado, acompanhe-o em outro terminal com `tail -f "CAMINHO_DO_LOG"`. O relatório e os logs podem conter os nomes dos arquivos do acervo e devem permanecer junto dos dados, fora do repositório público.

O relatório parcial mantém os detalhes técnicos em `failures[].details`: classe da exceção, `errno`/`errno_name` para falhas de acesso ou espaço, `tool_exit_code` para ferramentas externas e caminho de `log`. CRC inválido recebe `reason: "crc_mismatch"`; um método ZIP não implementado informa `compression_method`. Uma listagem JSON inválida registra posição, linha e coluna, sem copiar seu conteúdo para o evento. O log local conserva até 64 MiB da saída da listagem e o final do diagnóstico da ferramenta. Uma falha ao gravar o diagnóstico não substitui a causa original já identificada.

A listagem de RAR usa `lsar -ja -nr`: JSON com Unicode escapado em ASCII, sem listar compactados internos como se fossem membros do arquivo externo. Essa opção é documentada pelo [manual do lsar](https://manpages.ubuntu.com/manpages/resolute/man1/lsar.1.html). JSON malformado continua recusado; mudar a representação não garante reparar uma listagem danificada.

Se aparecer `7z ou ZIP dividido exige 7-Zip`, instale `sudo apt-get install -y 7zip` e confira `command -v 7z` ou `command -v 7zz`. Depois repita o comando de extração. Os conjuntos confirmados são aproveitados. Um conjunto pendente que falha novamente não impede a tentativa de outros conjuntos independentes; uma área já confirmada que tenha sido alterada continua bloqueando a retomada antes de movimentar seus arquivos.

Nomes de arquivos finais terminados em espaço ou ponto continuam recusados para evitar nomes equivalentes ou incompatíveis no destino. O campo `details.member` identifica o membro recusado. A recusa se refere ao caminho **dentro do compactado**; renomear somente o arquivo `.rar` não corrige o membro.

Para RAR com espaço ou ponto no fim de um componente de **pasta**, o programa pode usar `unrar e` em uma única chamada: os arquivos saem diretamente na área de trabalho plana, sem criar as pastas incompatíveis. Todos os caminhos originais são validados antes, e os nomes finais precisam ser seguros e únicos, inclusive após comparar caixa e Unicode. Colisões continuam recusadas antes da extração. Essa alternativa não renomeia arquivos, não aceita travessia ou links e não descarta arquivos regulares. Diretórios vazios não são criados nesse modo, coerente com o resultado final plano; o RAR original continua preservado. Conjuntos compostos somente por diretórios incompatíveis são recusados. O comando `e` está descrito no [manual UnRAR do Ubuntu](https://manpages.ubuntu.com/manpages/jammy/man1/unrar-nonfree.1.html).

O 7-Zip agora distingue `encrypted_member` (senha), `anti_item` (item de exclusão), `alternate_stream` (fluxo alternativo), `link_member` e `special_member` em `details.reason`, com o atributo correspondente em `details.flag`. Um arquivo criptografado exige sua senha correta; este fluxo não tenta descobrir senhas e mantém a recusa. CRC inválido ou falta do diretório ZIP também não são contornados publicando saídas parciais: preserve os originais e obtenha uma cópia íntegra ou confirme o formato antes de tentar novamente.

`--max-depth 32` limita o aninhamento de compactados; não limita a quantidade de subpastas normais de cada arquivo. Ao atingir o limite, o programa preserva o que falta processar e informa o problema. O comando não promete concluir um compactado danificado ou incompleto.

## Ferramentas

Referências oficiais: [lsar e suas opções no Ubuntu](https://manpages.ubuntu.com/manpages/resolute/man1/lsar.1.html), [7zz no Ubuntu](https://manpages.ubuntu.com/manpages/resolute/man1/7zz.1.html).
