# Gerar um SQLite independente só com registros do DF

O script `scripts/exportar_uf.py` cria um **novo arquivo SQLite autossuficiente**, com tabela física e índice por CPF. Depois de concluído, basta copiar **somente `DF.sqlite`** para consultar em outro computador. Não depende de views, do banco original, do projeto Python ou de arquivos anexos para executar consultas normais em SQLite.

O recorte corresponde **ao formato de texto de 16 campos separados por `|`**, com UF na sexta posição, CPF na terceira, nome na quarta, município na oitava e valor na décima sexta. Os nomes restantes são genéricos porque ainda não foi fornecido o cabeçalho oficial. Outros formatos, incluindo CSV/XLSX já estruturados em JSON sem o campo `texto` com esse layout, não são incluídos automaticamente. Outros arquivos com um layout diferente precisam de mapeamento próprio. O comando abaixo salva no HD de 12 TB, em uma pasta `DF` separada da origem, conforme a escolha do usuário.

## Executar no Linux

Se houver um `COUNT` demorado no prompt `sqlite>`, cancele essa consulta com Ctrl+C e saia com `.exit`. Execute a extração com o banco original parado, sem importar ou verificar ao mesmo tempo; consultas pesadas concorrentes também disputam o HD. O destino deve ficar **fora da pasta da origem**, com espaço livre suficiente para o recorte e seus índices. Para salvar no mesmo HD, ele precisa aceitar gravação; a conexão SQLite com o banco original continua sendo de leitura. Ler e gravar no mesmo HD pode aumentar o tempo da preparação. Um destino em SSD é opcional.

Não requer Docker nem pacotes Python adicionais. Use Python 3.11+ e o projeto atualizado:

```bash
PROJETO="$HOME/LeitorDeDados-linux"
PASTA="/run/media/rodrigo/12TB/AUX EMERGENCIAL"
BANCO="$PASTA/AUX EMERGENCIAL.sqlite"
if [ ! -f "$BANCO" ]; then
  BANCO="$PASTA/.AUX EMERGENCIAL.importando.sqlite"
fi

git -C "$PROJETO" pull --ff-only &&
sudo mount -o remount,rw "/run/media/rodrigo/12TB" &&
python3 "$PROJETO/scripts/exportar_uf.py" \
  --source "$BANCO" \
  --output "/run/media/rodrigo/12TB/DF/DF.sqlite" \
  --uf DF
```

Pode executar dentro do tmux para manter a carga após desconectar o SSH. Se interromper, execute o mesmo comando para retomar a partir do último intervalo de IDs confirmado. O lock do destino é liberado pelo sistema quando o processo morre; não exige apagar uma reserva manualmente. A retomada requer a mesma origem e UF, com o banco original inalterado. Uma origem movida, substituída ou modificada exige outro destino para uma nova extração.

O extrator aceita catálogos do consolidador com `registros.id INTEGER PRIMARY KEY`, a estrutura nova do projeto. Exige fontes importadas completamente (`fontes.completo=1`), sem journal/WAL pendente na origem. Um catálogo provisório já carregado pode ser lido, mas cada registro DF é conferido pelo seu hash original e o novo arquivo passa em verificação própria. Não altera o estado da carga original nem executa a limpeza dos seus arquivos.

## O que faz e quanto trabalho exige

1. Abre a origem em [modo somente leitura do SQLite](https://sqlite.org/uri.html), mantendo uma leitura consistente. Não usa `immutable=1` para ignorar locks.
2. Percorre os IDs em ordem crescente, em intervalos de até 100 mil (`--batch-ids`). Cada intervalo faz um pré-filtro literal `|DF|` no JSON armazenado, evitando interpretar JSON em todas as linhas.
3. Nos candidatos, separa o campo `texto`, exige exatamente 16 posições e confirma `DF` na sexta. `DF` em outro campo ou `DFX` não basta. Preserva valores vazios, aspas, Unicode e zeros iniciais.
4. Confere o SHA-256 original das linhas selecionadas e grava colunas físicas no destino. Limita o payload acumulado de cada lote a aproximadamente 32 MiB, além de objetos Python e caches; pode confirmar antes do limite de IDs.
5. Confirma registros e checkpoint na mesma transação. Não descarta duplicatas por CPF: a mesma pessoa pode ter vários registros diferentes. O índice único do hash conserva a regra de registro inteiro.
6. Cria os índices de CPF e hash, executa `integrity_check` e reconcilia todas as linhas do recorte com seu JSON e hash originais. Só publica o nome final depois de concluir e fechar o banco.

**A primeira extração ainda lê a tabela original inteira uma vez.** Não há índice de UF na origem para pular diretamente para DF. O ganho é fazer essa seleção uma vez e consultar depois apenas o recorte físico, com índice por CPF. A velocidade depende do HD, do tamanho das linhas e da quantidade de candidatos; os testes pequenos não estabelecem prazo para 152 milhões de registros.

O cache de origem tem padrão de 256 MiB (`--cache-mib`, de 16 a 4096), além do cache de destino de aproximadamente 64 MiB, lotes e processo. Não calcula um hash integral do arquivo de origem antes de cada retomada: verifica caminho por hash, dispositivo/inode, tamanho, mtime e maior ID, enquanto a leitura consistente e a conferência por registro protegem o recorte. Essas verificações não são uma garantia forense contra alterações externas que deliberadamente preservem os metadados.

## Progresso e arquivo para transferência

Durante a preparação, os dados ficam em `/run/media/rodrigo/12TB/DF/.DF.sqlite.parcial`. Não copie esse arquivo como resultado concluído.

- `subset_started`: mostra o ID de retomada e o maior ID da origem.
- `scanning_ids`: informa o intervalo que está sendo examinado.
- `subset_committed`: informa o checkpoint, a quantidade de registros DF e a porcentagem do **intervalo de IDs** percorrido. Buracos nos IDs não são linhas; o contador não representa a quantidade de registros de origem lidos.
- `building_subset_indexes`: criação dos índices de consulta.
- `verifying_subset` / `subset_rows_verified`: verificação do recorte.
- **`complete`: arquivo final pronto para copiar.**

Somente nessa conclusão aparece `/run/media/rodrigo/12TB/DF/DF.sqlite`. O arquivo `DF.sqlite.lock` é uma pequena reserva local e não precisa ser transferido. O SQLite final usa journal DELETE e está fechado, sem depender de WAL/SHM. A criação usa transações com `synchronous=EXTRA`; um parcial próprio com journal quente é recuperado pelo SQLite na retomada. Não apague journals manualmente. O fluxo ainda precisa ser validado no exFAT de destino; falhas de filesystem devem ser diagnosticadas, sem forçar uma montagem com erros.

## Consultar o recorte

```bash
sqlite3 -readonly -header -column "/run/media/rodrigo/12TB/DF/DF.sqlite" \
  "SELECT cpf,nome,uf,municipio,valor FROM registros_uf LIMIT 10;"
```

```sql
SELECT cpf, nome, municipio, valor
FROM registros_uf
WHERE cpf = '00000000000'
LIMIT 10;

SELECT COUNT(*) AS total_df FROM registros_uf;
```

Substitua os zeros pelo CPF desejado. Para conferir o total confirmado sem recontar linhas:

```sql
SELECT valor AS total_df FROM configuracao WHERE chave='registros';
```

`registros_uf` contém os 16 campos, `id` da origem, `hash`, `fonte_id`, `tabela_origem` e `dados_original`. O JSON original é preservado para auditoria, inclusive se tiver campos adicionais; isso aumenta o espaço usado. `fontes` guarda apenas os arquivos relativos que contribuíram com registros do recorte. Nenhuma consulta depende do caminho do banco original. `configuracao` registra UF, contadores e informações técnicas de retomada; o caminho absoluto da origem fica representado por hash.

O índice CPF é não único. `uf` tem uma restrição que aceita somente a UF escolhida ao criar o recorte. O uso de [índices SQLite](https://sqlite.org/lang_createindex.html) beneficia as consultas correspondentes, mas não torna automaticamente rápido todo filtro possível, como buscas por trecho do nome. Preserve o arquivo concluído sem alterações se quiser continuar usando os contadores de preparação como referência.
