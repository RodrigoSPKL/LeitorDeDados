# Um SQLite com telefones DDD 61 e endereços UF DF

`scripts/exportar_contatos.py` gera um arquivo independente com duas tabelas físicas e todos os campos originais em `TEXT`:

| Tabela | Filtro exato | Campos para cruzar |
| --- | --- | --- |
| `telefones` | `ddd = '61'` | `documento`, `ddd`, `telefone` |
| `enderecos` | `uf = 'DF'` | `documento`, `cep`, `uf`, `cidade` |

As seleções são independentes. Um telefone com DDD 61 entra mesmo que não exista endereço DF correspondente, e um endereço DF entra mesmo que não exista telefone DDD 61 para seu documento. Não se trata de filtrar apenas pessoas que atendam aos dois critérios. Os filtros comparam os valores completos, preservando a formatação: `061`, `61 ` e `DFX` não são convertidos em `61` ou `DF`.

O resultado remove somente registros inteiramente iguais, pela regra de SHA-256 dos nomes e valores de todos os campos, e preserva vários telefones/endereços da mesma pessoa. Os hashes dos registros selecionados são conferidos antes da cópia. A origem permanece somente leitura; CSVs, banco de trabalho e o recorte anterior do auxílio não são apagados nem atualizados.

## Criar no HD de 12 TB

Este comando usa o banco de trabalho que já terminou a leitura dos CSVs. Não depende da conclusão da deduplicação global que falhou. Também aceita um banco final do importador que já tenha sido verificado. Use Python 3.11+; não exige Docker nem novas dependências Python. Execute com o importador parado, dentro de `tmux`, para manter a operação após desconectar o SSH.

```bash
PROJETO="$HOME/LeitorDeDados-linux"
HD="/run/media/rodrigo/12TB"
PASTA="$HD/Cellphone/BASE DADOS TELEFONE E ENDEREÇO 15.03"

df -h "$HD"

git -C "$PROJETO" pull --ff-only &&
python3 "$PROJETO/scripts/exportar_contatos.py" \
  --source "$PASTA/TelefonesEnderecos.sqlite.work/stage.sqlite" \
  --output "$HD/DF/Contatos_DF.sqlite" \
  --ddd 61 \
  --uf DF \
  --batch-ids 100000 \
  --cache-mib 1024
```

O comando cria o diretório de destino se necessário e recusa sobrescrever um banco alheio. `DF/DF.sqlite`, criado anteriormente com dados do auxílio, continua sendo um arquivo separado. O destino novo é `DF/Contatos_DF.sqlite`.

A primeira extração precisa percorrer as tabelas originais, porque o banco de trabalho ainda não tem índices de DDD/UF. O filtro é feito pelo SQLite antes de transferir linhas ao Python. A leitura segue intervalos de ROWID em ordem crescente, confirma lotes e retoma após o último intervalo confirmado. Só os registros selecionados entram no estágio do recorte e na ordenação de deduplicação, evitando ordenar toda a base nacional novamente. O prazo depende do disco e do tamanho do recorte; não há previsão a partir dos testes pequenos.

## Progresso e retomada

As mensagens mostram a tabela em processamento, os intervalos de ROWID, contadores de registros selecionados e, quando disponível, o percentual do intervalo de IDs percorrido. Esse percentual não representa a conclusão de todas as etapas: ainda há ordenação, índices e verificação.

Se interromper, repita exatamente o mesmo comando, mantendo a origem inalterada. O destino usa seus próprios arquivos `Contatos_DF.sqlite.work/` e `Contatos_DF.sqlite.parcial`, ao lado do arquivo final. Os lotes já confirmados ficam disponíveis para retomada. Preserve esses arquivos e os journals. Operações de ordenação ou criação de índice interrompidas antes do commit podem precisar ser refeitas.

O espaço precisa comportar o banco original, os registros selecionados em preparação, o recorte final e seus temporários/índices. A falha SQLite anterior continua precisando de diagnóstico se voltar a ocorrer; o recorte menor reduz o trabalho da deduplicação, mas não corrige falhas de hardware, memória ou filesystem. A CLI mostra o código SQLite em caso de erro, sem imprimir cadastros.

Espere a mensagem **`complete`**. Depois disso, apenas `Contatos_DF.sqlite` é necessário para copiar e consultar em outro computador. O banco usa tabelas físicas e índices locais; não depende de views ligadas à origem.

## Consultar as duas tabelas

```bash
BANCO="/run/media/rodrigo/12TB/DF/Contatos_DF.sqlite"

sqlite3 -readonly -header -column "$BANCO" \
  "SELECT documento, ddd, telefone, whatsapp FROM telefones LIMIT 10;"

sqlite3 -readonly -header -column "$BANCO" \
  "SELECT documento, cep, uf, cidade, bairro, endereco FROM enderecos LIMIT 10;"
```

Os índices de `documento` permitem procurar CPF/CNPJ mantendo zeros iniciais. As tabelas também têm os índices de telefone e endereço do importador, além do hash único por registro completo. Um documento pode ter vários telefones e endereços; um `JOIN` pode, portanto, produzir várias linhas por pessoa.

## Cruzar posteriormente com o SQLite do auxílio

O SQLite permite consultar dois arquivos na mesma conexão por [ATTACH DATABASE](https://www.sqlite.org/lang_attach.html). O exemplo abaixo abre os dois arquivos existentes em [modo somente leitura por URI](https://www.sqlite.org/uri.html), explicitamente habilitado na conexão Python. Usa o CPF fictício `00000000000`: substitua pelo valor desejado.

```bash
python3 - <<'PY'
from contextlib import closing
from pathlib import Path
import sqlite3

base = Path('/run/media/rodrigo/12TB/DF')
with closing(sqlite3.connect((base / 'Contatos_DF.sqlite').as_uri() + '?mode=ro', uri=True)) as c:
    c.execute('PRAGMA query_only=ON')
    c.execute('ATTACH DATABASE ? AS auxilio', ((base / 'DF.sqlite').as_uri() + '?mode=ro',))
    rows = c.execute('''
        SELECT a.cpf, a.nome, t.ddd, t.telefone
        FROM auxilio.registros_uf AS a
        JOIN main.telefones AS t ON t.documento = a.cpf
        WHERE a.cpf = ?
        LIMIT 10
    ''', ('00000000000',))
    for row in rows:
        print(row)
PY
```

A correspondência é exata entre `documento` e `cpf`. Não há remoção automática de pontuação, preenchimento ou conversão numérica; formatações diferentes precisam ser tratadas conscientemente antes de definir outro cruzamento. O arquivo de contatos é independente e pode ser anexado a outros SQLite compatíveis do mesmo modo.
