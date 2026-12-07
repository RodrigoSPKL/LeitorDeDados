# Terceira base com todas as colunas unificadas por documento

`scripts/unificar_bases.py` cria um terceiro arquivo, `DF_Unificada.sqlite`, com uma tabela física `registros`. As duas bases anteriores são abertas somente para leitura e permanecem preservadas:

- `DF.sqlite`: registros do auxílio, identificados por `cpf`.
- `Contatos_DF.sqlite`: telefones e endereços, identificados por `documento`.

O identificador comum no resultado é `documento`, do tipo `TEXT`, com zeros iniciais e formatação preservados. O índice dessa coluna não é único: um documento pode aparecer em muitas linhas.

## Regra de combinação

Para cada documento não vazio, entram todas as combinações disponíveis entre auxílio, telefones e endereços. Por exemplo, 2 registros de auxílio × 2 telefones × 3 endereços produzem 12 linhas. Uma fonte ausente contribui com campos `NULL`, mantendo as linhas das outras fontes. Documentos exclusivos de qualquer uma das três tabelas também entram.

Um campo vazio já presente na origem continua como texto vazio; isso é diferente de `NULL`, que representa uma fonte ausente. Documentos vazios ou compostos apenas de espaços em branco nunca são relacionados uns com os outros: cada registro sem identificador é mantido separadamente. Documentos não vazios são comparados exatamente, incluindo valores de preenchimento como sequências de zeros. A ferramenta não valida dígitos de CPF/CNPJ nem remove pontuação ou espaços de um identificador preenchido.

As combinações indicam somente uma igualdade de documento nas fontes. Não comprovam que um telefone estava vinculado àquele endereço em uma data específica. Os campos de atualização de cada origem continuam separados.

## Colunas disponíveis

Além de `id`, hash de integridade e três IDs de origem, a tabela preserva os campos das três fontes:

| Grupo | Colunas |
| --- | --- |
| Chave comum | `documento` |
| Nome | `nome`, vindo do auxílio; pode ser `NULL` quando não houver auxílio correspondente |
| Auxílio | `auxilio_campo01`, `auxilio_campo02`, `auxilio_campo05`, `auxilio_uf`, `auxilio_campo07`, `auxilio_municipio`, `auxilio_campo09` até `auxilio_campo15`, `auxilio_valor` |
| Proveniência do auxílio | `auxilio_id`, `auxilio_fonte_id`, `auxilio_tabela_origem`, `auxilio_dados_original`, `auxilio_arquivo_origem` |
| Telefone | `telefone_id`, `telefone_tipo_pessoa`, `ddd`, `telefone`, `telefone_fone_nota`, `telefone_classificacao`, `telefone_dtatualizacao`, `telefone_bloqueio`, `telefone_blacklist`, `telefone_cpfvalido`, `whatsapp` |
| Endereço | `endereco_id`, `endereco_tipo_pessoa`, `cep`, `uf`, `cidade`, `bairro`, `endereco`, `latitude`, `longitude`, `endereco_dtatualizacao` |

Os campos `campoNN` continuam genéricos porque o cabeçalho oficial do auxílio não foi fornecido. O JSON original e a identificação do arquivo de auxílio são preservados para permitir conferir esses campos. Datas, valores, coordenadas, documentos e outros dados textuais não são convertidos em números. Os IDs de proveniência permanecem inteiros.

O hash da linha inclui os dados e a proveniência da combinação. Ele serve para conferir a integridade; não é usado para reduzir o resultado a uma linha por pessoa. Combinações de registros de origem distintos são preservadas.

## Executar no Linux

Use os dois arquivos finais fechados e sem cargas concorrentes. Recomenda-se `tmux` para manter a execução após desconectar o SSH. Python 3.11+ e o projeto atualizado são suficientes; não exige Docker ou novas dependências.

```bash
PROJETO="$HOME/LeitorDeDados-linux"
PASTA="/run/media/rodrigo/12TB/DF"

df -h "$PASTA"

git -C "$PROJETO" pull --ff-only &&
python3 "$PROJETO/scripts/unificar_bases.py" \
  --auxilio "$PASTA/DF.sqlite" \
  --contatos "$PASTA/Contatos_DF.sqlite" \
  --output "$PASTA/DF_Unificada.sqlite" \
  --batch-ids 1000 \
  --cache-mib 1024
```

A execução calcula primeiro a quantidade exata de linhas esperadas, usando os índices de documento. Isso evita materializar uma junção apenas para descobrir seu tamanho. Para obter somente essa previsão, sem criar o destino, acrescente `--planejar` ao comando. Nesse modo, a mensagem de conclusão do planejamento não indica que um banco tenha sido criado.

`--max-rows` permite estabelecer um limite opcional para a quantidade prevista. Se o limite for excedido, a ferramenta recusa a materialização. Sem esse argumento, não há um limite arbitrário de linhas: continuam valendo os limites do SQLite, as verificações de espaço e a capacidade do disco. Valores de preenchimento muito repetidos podem gerar grandes produtos; eles são contabilizados sem serem alterados ou excluídos silenciosamente.

## Preparação, espaço e retomada

As fontes são reorganizadas em uma área de trabalho por documento antes dos cruzamentos. Isso evita buscar o conteúdo de milhões de registros aleatoriamente pelos índices das bases originais. Cada origem é conferida pelo seu hash; a gravação da tabela unificada é feita por lotes dos registros principais, com dados e checkpoint confirmados na mesma transação.

O arquivo final pode ficar muito maior que a soma das fontes, devido às combinações por documento. Também é necessário espaço para a preparação e os temporários. As verificações de espaço não garantem que o disco não ficará cheio durante a execução, por exemplo se outros processos consumirem espaço. Os testes fictícios não estabelecem prazo para as bases reais.

Se interromper, preserve o `.parcial`, a pasta `.work` e os journals associados ao destino. Repita o mesmo comando para retomar. A preparação ou criação de índice que não chegou ao commit pode precisar ser refeita; lotes da tabela unificada já confirmados são retomados pelo checkpoint. A retomada exige as mesmas fontes inalteradas e as mesmas regras de combinação.

Durante a execução aparecem contagens de planejamento, preparação das fontes, lotes de unificação, criação de índice e verificação. As mensagens de heartbeat indicam que o processo continua aberto. A contagem prevista é a do resultado completo, não a quantidade de pessoas distintas.

O nome final `DF_Unificada.sqlite` só é publicado depois das verificações. Espere **`complete`**. Depois basta copiar esse arquivo; suas consultas não dependem dos arquivos originais nem de anexos externos.

## Consultar a terceira base

```bash
sqlite3 -readonly -header -column "/run/media/rodrigo/12TB/DF/DF_Unificada.sqlite" \
  "SELECT documento, nome, ddd, telefone, cep, uf, cidade, endereco, auxilio_valor
   FROM registros
   LIMIT 10;"
```

Filtrar pelo documento usa o índice não exclusivo e preserva o zero inicial:

```sql
SELECT documento, nome, ddd, telefone, whatsapp,
       cep, uf, cidade, bairro, endereco,
       auxilio_valor, telefone_dtatualizacao, endereco_dtatualizacao
FROM registros
WHERE documento = '00000000000'
LIMIT 100;
```

O identificador acima é fictício. Os dados da terceira base são um cruzamento das informações armazenadas nas fontes, sem atualização automática ou comprovação da situação atual dos cadastros.
