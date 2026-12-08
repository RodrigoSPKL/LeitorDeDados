# Desempenho da extração e organização na raiz

A otimização se concentra no trabalho repetido de descoberta, reserva de nomes e progresso. A velocidade de descompactar os dados também depende do formato, do codec, da ordem dos membros e do HD. As mudanças no controle de arquivos não estabelecem um prazo para extrair todo o acervo.

## O que estava custando trabalho desnecessário

Ao publicar cada arquivo, a versão anterior enumerava novamente a raiz inteira e relia os nomes dos destinos já registrados. Com muitos arquivos, a quantidade de nomes examinados crescia quadraticamente. A versão otimizada mantém as reservas de nomes em memória durante a execução e acrescenta cada destino escolhido ao mesmo conjunto. A publicação continua recusando sobrescrita de forma atômica.

Na descoberta, a versão anterior já agrupava as famílias de volumes. A revisão passou a classificar cada entrada uma única vez, reaproveitando metadados de `DirEntry` e expressões regulares previamente compiladas. A documentação do Python explica que `scandir` fornece metadados junto com as entradas e pode evitar chamadas extras ao sistema. Também é importante a ressalva: `os.walk` já usa `scandir` desde o Python 3.5; apenas trocar o nome da função não comprova ganho. A mudança reduz classificações e verificações redundantes. [Referência do Python 3.12](https://docs.python.org/3.12/library/os.html#os.scandir).

## Lotes com progresso persistente

O parâmetro `--batch-files` controla quantos movimentos são planejados por lote. O padrão é 128. Para cada lote, os destinos são reservados no SQLite antes dos renomes; os diretórios alterados são sincronizados antes de marcar os movimentos como concluídos. Uma interrupção deixa um plano que permite reconciliar o arquivo na origem ou no destino, sem criar outro nome a cada tentativa.

A recomendação de agrupar mudanças em transações vem da própria documentação do SQLite: o custo da confirmação persistente pode dominar muitas operações pequenas. Isso não justifica desabilitar a sincronização; a configuração do progresso usa `synchronous=EXTRA` com journal `DELETE`. Em rollback journal, `EXTRA` acrescenta a sincronização do diretório após retirar o journal, reforçando a persistência da confirmação. [FAQ do SQLite](https://www.sqlite.org/faq.html#q19), [PRAGMA synchronous](https://www.sqlite.org/pragma.html#pragma_synchronous).

O protocolo considera também os nomes no filesystem. O manual Linux esclarece que sincronizar o arquivo não garante, por si só, a persistência da entrada no diretório; por isso a sincronização dos diretórios permanece necessária. A documentação de atomicidade do SQLite também descreve a dependência das garantias do armazenamento. [fsync(2)](https://man7.org/linux/man-pages/man2/fsync.2.html), [atomicidade do SQLite](https://www.sqlite.org/atomiccommit.html).

## Executar a versão otimizada

```bash
PROJETO="$HOME/LeitorDeDados-linux"

git -C "$PROJETO" pull --ff-only &&
python3 "$PROJETO/scripts/extrair_achatar.py" \
  --folder "/run/media/rodrigo/12TB/Personas" \
  --max-depth 32 \
  --batch-files 128
```

O trabalho em `backup/extrair-achatar/` deve ser preservado para retomar uma execução anterior. Atualizar o código não atualiza um processo Python que já está aberto; o próximo início usa a nova versão. Mantenha o comando em `tmux` durante trabalhos longos, conforme o [manual de extração](extrair-achatar.md).

Por padrão, a saída resume o progresso dos lotes. Acrescente `--verbose-files` para mostrar cada movimentação individual ao diagnosticar um problema; essa opção aumenta o volume de mensagens no terminal.

## Paralelismo e disco mecânico

Os conjuntos continuam sendo extraídos um por vez por padrão. A FAQ do 7-Zip observa que acessos em uma ordem desfavorável podem reduzir a velocidade em HDDs por causa do custo de posicionamento. Para este HD USB mecânico, evitar vários conjuntos competindo pelo mesmo disco é uma decisão conservadora de implementação; a fonte não estabelece que essa política sempre vencerá em qualquer computador. O uso de várias CPUs por um descompactador depende do formato e da implementação e não equivale a um ganho proporcional ao número de núcleos. [FAQ oficial do 7-Zip](https://www.7-zip.org/faq.html).

Não foram alterados o algoritmo nem o nível de compressão dos arquivos recebidos. A extração continua conferindo erros, volumes, membros e saídas. Compactados corrompidos, protegidos por senha ou incompletos permanecem sujeitos às falhas documentadas.

## Benchmark reproduzível com arquivos fictícios

O benchmark cria uma pasta temporária exclusiva dentro do diretório escolhido, gera arquivos pequenos em subpastas, executa a organização e confere quantidade, nomes e conteúdo. Somente essa pasta temporária é removida. Ele não usa os arquivos já existentes na pasta escolhida como entrada e não deve ser executado ao mesmo tempo que a extração real no mesmo HD.

```bash
python3 "$HOME/LeitorDeDados-linux/scripts/benchmark_extracao.py" \
  --directory /tmp \
  --files 1000 \
  --bytes-per-file 128 \
  --runs 3 \
  --batch-files 128
```

Sem `--baseline-module`, as variantes usam o código atual e diferem apenas no lote de um arquivo ou de 128 arquivos. Ambas mantêm a mesma política de persistência. `--collisions` gera arquivos com o mesmo nome em subpastas diferentes para exercitar a reserva de nomes.

O JSON informa as medianas, os arquivos por segundo, a política de sincronização solicitada e contadores de transações SQL, enumerações da raiz, renomes e chamadas de sincronização de diretórios. Os contadores são instrumentados durante as duas variantes. A criação e a conferência das entradas ficam fora do cronômetro; o script não limpa o cache do sistema operacional. A ordem das variantes é alternada entre as repetições.

`--baseline-module /caminho/conhecido/flatten_anterior.py` permite uma terceira comparação com uma cópia local conhecida do orquestrador anterior. Esse arquivo Python é carregado como código, usa o backend atual e pode manter uma política de sincronização diferente. Portanto, essa comparação mede as versões do orquestrador e precisa ser descrita como tal; não é uma medição isolada de todo o extrator antigo.

Este ensaio mede a organização de arquivos já descompactados. Não inclui CPU de RAR/7z, CRC, leitura e escrita de grandes cargas compactadas, recuperação após queda de energia real, filesystem exFAT nem o HD USB do usuário. Um ganho nesse ensaio não é uma previsão para a duração da extração completa.

## Medições realizadas

Foram organizados 1.000 arquivos fictícios de 128 bytes, com três repetições por variante e conferência dos mesmos nomes, quantidades e hashes em todos os resultados. A criação e a conferência ficaram fora do cronômetro; o trace SQL e os contadores estavam ativos, e os caches do sistema não foram descartados. As medianas abaixo medem somente essa fase de organização.

| Ambiente | Orquestrador anterior, `FULL` | Atual, lote 1, `EXTRA` | Atual, lote 128, `EXTRA` | Anterior ÷ lote 128 | Lote 1 ÷ lote 128 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Windows, CPython 3.14.7, SQLite 3.50.4 | 11,089500 s | 8,532838 s | 3,015830 s | 3,677 vezes | 2,829 vezes |
| Ubuntu/WSL em `/tmp`, CPython 3.12.3, SQLite 3.45.1 | 11,041414 s | 13,245844 s | 0,643694 s | 17,153 vezes | 20,578 vezes |

A variante anterior carregou uma cópia do orquestrador anterior usando o backend atual. Sua comparação com o lote 128 inclui as mudanças no controle de nomes e movimentos e a política mais forte de persistência; não isola uma única alteração. Já a comparação dos lotes 1 e 128 usa o mesmo código atual e `EXTRA` nos dois casos. No Ubuntu, a execução em lote 1 ficou mais lenta que a variante anterior nesse ensaio; isso também mostra por que a política de sincronização precisa ser informada junto dos tempos.

Os contadores da primeira repetição foram iguais nos dois ambientes:

| Operação contada | Orquestrador anterior | Atual, lote 128 |
| --- | ---: | ---: |
| `COMMIT` observados pelo trace SQLite | 2.001 | 17 |
| Chamadas de `Path.iterdir()` na raiz | 1.002 | 3 |
| Entradas da raiz percorridas nessas chamadas | 509.509 | 1.018 |
| Chamadas Python de sincronização de diretórios | 2.001 | 29 |

Esses números não contam as sincronizações internas executadas pelo SQLite em C, inclusive as adicionais de `EXTRA`; chamadas de função também não equivalem a operações físicas do dispositivo. Eles demonstram a redução do trabalho repetido na aplicação, não uma taxa de gravação do HD.

Em um microensaio separado de classificação/descoberta no Windows, com 4.000 arquivos, 1.250 conjuntos e três repetições, as medianas foram 0,403649 s antes e 0,081881 s depois, uma relação de 4,93 vezes. Essa medição é isolada e não é um ganho da extração completa.

O `/tmp` testado pertence ao disco virtual do WSL. Nenhum desses ensaios foi executado no HD USB exFAT de 12 TB nem nas cargas reais de RAR/7z. Os resultados não garantem as mesmas relações de velocidade no acervo.
