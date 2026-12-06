# Validação da entrega

Ambiente de desenvolvimento: Windows, CPython 3.14 e ambiente virtual local; dependências fixadas em `requirements.lock.txt`. O container tem alvo Python 3.12/Linux e ainda não foi executado neste ambiente, pois Docker não está disponível. Os scripts de orquestração também são exercitados em Git Bash com comandos externos simulados, sem executar containers.

## Verificações realizadas

**245 testes automatizados foram executados: 242 passaram e 3 foram ignorados**, porque o Windows deste ambiente não permite criar os links simbólicos exigidos por esses casos. Também foram executadas as verificações por CLI e HTTP abaixo.

- Testes automatizados de importação CSV/JSONL, normalização, zeros iniciais, lotes, fontes mistas, falhas e publicação de versões.
- Testes de descoberta e extração recursiva ZIP, ZIP64 e TAR com gzip/bzip2/xz; cache, diretórios aninhados, preservação dos originais, limites de expansão, metadados e caminhos inválidos.
- Testes reais dos parsers de RAR3/RAR5 com conteúdo armazenado sem compressão; a disponibilidade do backend foi simulada, sem executar `unar`. O caminho de RAR comprimido ainda exige teste no Linux com o backend instalado.
- Testes de tabelas reais por pasta/esquema, partes com colunas em ordens diferentes, bancos SQLite de origem, duplicatas, arquivos inalterados e retomada por arquivo após falha.
- Diagnóstico de CSV inválido sem valores dos registros: quantidade de colunas, registros multilinha, aspas incompletas, origem dentro de ZIP no relatório privado, preservação dos arquivos confirmados e recuperação com separador explícito.
- Fluxo completo iniciado com a pasta atual como entrada, sem `--folder`: ZIP contendo TAR.GZ contendo CSV, consulta dos resultados publicados, pasta original chamada `data` preservada e nova execução sem reconstrução.
- Testes de consultas SQLite reais, os quatro acessos, ausência de fan-out entre lookups, payload original, paginação preservada após nova publicação e cursores inválidos/expirados.
- Testes de leitura imutável, corrupção detectada por checksum, arquivos ausentes, saturação, timeout e limite de resultados.
- Testes de API: autenticação, readiness, segredo em arquivo, erros sem ecoar dados pessoais, corpo limitado e paginação sobre banco real.
- Geração idempotente de credenciais, preservação das existentes em falhas de propriedade/permissão e rejeição de filesystem que ignora modo privado, com falhas simuladas sem mostrar segredos.
- Scripts Bash executados com comandos externos simulados: preparação no host, recusa antecipada de rootless/userns, `DATA_PATH` preservado, origem somente leitura, `WORK_PATH` externo, exclusão de saídas internas e rejeição de destino igual/ancestral à origem. Isso não executa Docker nem valida um filesystem exFAT real.
- Validação estática de Compose, arquivos UTF-8, caminhos, documentação e pacote de distribuição.
- Script de extração e backup de RARs com backend simulado: nomes com espaços, multipartes, exclusão de backups, extração recursiva, originais preservados em falhas e proteção contra sobrescrita. O backend `unar` real ainda exige validação no Linux de destino.
- Diagnóstico de extração com código de retorno, log completo do `unar`, trecho final limitado sem controles de terminal, erros de listagem e relatório persistido em `backup/last-extraction-report.json`.
- Backend UnRAR simulado: extração completa antes do backup, arquivos preservados e diagnóstico em caso de CRC, dependência conferida antes de mutações e recusa de membros com nomes equivalentes. Os dois backends reais precisam ser confirmados no Linux de destino.
- Limpeza de parciais: prévia sem alterações, quarentena reversível e exclusão apenas dos diretórios temporários selecionados; preservação dos completos, backups e nomes com `(2)`; recusa de alvos externos, links simulados, identidade substituída e reservas de extração ativas.
- Reset a partir de backup com backend simulado: teste integral antes de apagar, originais preservados, ausência de RARs abortando sem exclusão, deduplicação por SHA-256 dos conjuntos, prevenção de repetição de aninhados, conflitos de versões recusados, pontos de montagem e raízes proibidos; falha após exclusão registrada com backup preservado.
- Consolidação SQLite com arquivos CSV, TXT livre e SQLite reais: hash global do registro completo, ordem de colunas, zeros iniciais, NULL/BLOB/tipos, espaços e linhas TXT vazias, CSV multilinha, leitura estrita e falhas sem exclusão. Retomada de lotes, colisão simulada de hash, hashes/contagens inconsistentes, fontes novas/modificadas/desaparecidas, identidade de pastas, formatos desconhecidos, reservas, falha de sincronização e limpeza interrompida são exercitados. A CLI foi executada como subprocesso a partir da pasta de dados, com importação, verificação e limpeza reais em diretório temporário de teste. O volume grande e o filesystem Linux/exFAT não foram exercitados.
- XLSX reais e fictícios gerados nos testes: abas múltiplas/ocultas/vazias, deduplicação com CSV, tipos de célula, zeros em texto, datas/durações, fórmulas e cache de resultados, dimensões declaradas incorretamente, linhas esparsas, cabeçalhos inválidos e dados além do cabeçalho. Dependências ausentes, proteção XML desativada, ZIP/XML corrompidos e interrupção com retomada preservam as fontes. Leitores são fechados também em falhas; os testes de exclusão usam arquivos reais no Windows. A instalação das dependências opcionais no Ubuntu de destino ainda deve ser executada.
- Codificação automática por arquivo: UTF-8 com/sem BOM, CP1252, UTF-16/32 nos dois byte orders, validação além da amostra e caracteres divididos entre blocos. Bytes inválidos, NUL e BOM truncado impedem exclusão. Retomada do provisório UTF-8 para auto inclui schema legado, fontes concluídas preservadas, remoção de interpretação parcial incorreta, restauração de registros compartilhados e rollback transacional de migração simulada. Fontes alteradas, separador diferente, política explícita incompatível e banco final impedem a mudança automática. Esses testes usam dados fictícios; não identificam a codificação do arquivo real do usuário.
- Desempenho do consolidador: lotes com orçamento de payload, deduplicação e colisão dentro/entre lotes, preservação da primeira origem, contadores globais, cache configurável sem reduzir `synchronous=FULL`, retomada de CSV sem serializar/hashar o prefixo confirmado e limite de checkpoint inválido. Reorganização de provisório legado copia hashes, JSON e proveniência para tabela rowid com índice separado; interrupção, contagem divergente e falta de espaço preservam a tabela anterior. Bancos novos não são recopiados e bancos finais não são reorganizados.
- Recorte UF independente com SQLite real: formato de 16 campos, UF na sexta posição, descarte de `DF` em outro campo e `DFX`, campos vazios, zeros e aspas, pessoas repetidas com registros diferentes, índice CPF usado no plano de consulta, UF restringida por CHECK e origem com conteúdo inalterado. Cópia do arquivo final foi consultada após remover a origem fictícia. Retomada por IDs, lock exclusivo, processo encerrado abruptamente com hot journal, origem alterada, saída alheia, fonte incompleta, hash inválido e falha de verificação foram exercitados. CLI e recorte vazio testados; sem benchmark do volume real e sem execução no HD exFAT do usuário.
- Benchmark de escrita isolada com dados fictícios no Windows/CPython 3.14.7/SQLite 3.50.4: seis resultados com os mesmos 112.500 registros únicos para 150 mil linhas. Com texto de 1024 bytes e cache de 16 MiB, medianas de 12,368 s no código antigo e 1,795 s com lotes e tabela rowid (6,89 vezes nesse cenário). Com texto de 512 bytes e cache de 64 MiB, só agrupar inserções na tabela antiga deu 1,03 vez. Não inclui leitura/conferência de fontes, reorganização ou validação final; não foi executado no HD USB/exFAT nem em 500 milhões de linhas. Comando e limites no [manual de consolidação](consolidar-sqlite.md#benchmark-reproduzível).
- Construção da demonstração CSV com cinco registros e de uma versão mista CSV/JSONL com sete registros; integridade completa e checksums conferidos.
- Servidor Uvicorn local real: liveness, readiness autenticado, duas páginas de consulta por CPF e HTML com CSP verificados por HTTP.
- JavaScript da interface: sintaxe e comportamento de estados, paginação, retry e renderização como texto verificados automaticamente.

A inspeção visual pelo navegador não foi concluída: a ferramenta de automação interrompeu a execução porque não conseguiu confirmar o endereço atual do navegador com segurança. Isso não afetou os testes HTTP ou as operações SQLite.

## Repetir os testes

Na raiz do projeto, após criar e ativar um ambiente virtual:

```bash
python -m pip install -r requirements-dev.txt
python -m unittest discover -s tests -v
python -m pip check
```

## Confirmar no Linux

Executar `bash scripts/linux-start.sh`, conferir o healthcheck autenticado e pesquisar `DEMO-001` na interface com a chave gerada no servidor. Em seguida testar importação das fontes reais com seus mapeamentos, verificar, publicar e restaurar uma cópia separada. Ajustar UID/GID se usar Docker rootless ou remapeamento de usuários.

Os exemplos e testes pequenos comprovam o funcionamento, não o desempenho em 20 bilhões de registros. O [plano de benchmark](plano-benchmark.md) continua necessário para capacidade, latência e recuperação. A preparação é monoprocesso e gera até 128 arquivos de consulta por versão. O catálogo retoma arquivos já confirmados; o snapshot ainda não retoma sua construção interna. Medir esses limites e o prazo antes da carga completa.
