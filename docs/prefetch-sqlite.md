# Testar leitura antecipada em uma verificação SQLite lenta

O script `scripts/prefetch_sqlite.py` é um auxiliar opcional para Linux x86-64. Pode ser executado enquanto o importador está em `checking_stage`, sem reiniciá-lo. Abre o banco somente para leitura e carrega pequenas regiões próximas à leitura atual no cache do Linux. Não executa SQL, não altera arquivos do banco, índices, checkpoints ou verificações e não muda parâmetros do sistema.

O caso motivador apresentou leituras de 4 KiB, aproximadamente 160–290 operações por segundo, espera de 3–6 ms e HD ocupado em cerca de 98% do tempo. As posições de leitura de `stage.sqlite` diminuíam nas amostras. A implementação da [verificação da árvore no SQLite](https://github.com/sqlite/sqlite/blob/master/src/btree.c) pode visitar o filho à direita e depois os demais em ordem inversa. Isso ajuda a explicar por que uma leitura antecipada configurada em 2 MiB não garante transferências grandes durante essa verificação. Esses sinais não identificam sozinhos fragmentação, defeito do disco ou problema USB.

O auxiliar espera observar leituras do processo apontadas para o mesmo arquivo e em ordem decrescente. Lê a janela atual e a anterior em blocos maiores. Por padrão, cada janela tem 16 MiB; isso não carrega o banco inteiro na memória. O cache do sistema continua sendo gerenciado pelo Linux. Não há descarte de cache nem reserva de dezenas de gigabytes de RAM.

## Executar um teste curto

Mantenha o importador no terminal original ou no `tmux`. Em outro terminal SSH, atualize o projeto e execute:

```bash
PROJETO="$HOME/LeitorDeDados-linux"
PASTA="/run/media/rodrigo/12TB/Cellphone/BASE DADOS TELEFONE E ENDEREÇO 15.03"

git -C "$PROJETO" pull --ff-only &&
sudo python3 "$PROJETO/scripts/prefetch_sqlite.py" \
  --pid 264353 \
  --database "$PASTA/TelefonesEnderecos.sqlite.work/stage.sqlite" \
  --seconds 60 \
  --window-mib 16
```

Troque `264353` pelo PID atual do importador, se ele mudou. `sudo` é usado para acessar os metadados de chamadas de sistema em `/proc`; o descritor do banco permanece somente leitura. O script exige Linux x86-64 e não instala dependências. A duração é aproximada: uma operação de disco em andamento pode atrasar o encerramento.

Para cancelar o teste, use `Ctrl+C` no terminal do auxiliar. Isso não interrompe o importador que está no outro terminal. Não execute várias cópias do auxiliar para o mesmo processo.

## Avaliar o resultado

Compare `importer_mib_per_second`, a taxa de leitura lógica do **importador** exibida pelo auxiliar, com a taxa anterior, de aproximadamente 1 MiB/s no caso diagnosticado. O auxiliar informa separadamente quantos bytes ele próprio leu em `prefetched_bytes`. Aumento apenas do tráfego do disco não comprova que a verificação ficou mais rápida: o critério é o avanço do processo principal.

`prefetch_complete` indica somente o término do teste auxiliar. A conclusão do banco continua sendo indicada por `complete` no terminal original do importador.

Enquanto o teste roda, também é possível observar outro terminal:

```bash
iostat -y -dxmz 2 3
```

Envie a saída completa do auxiliar antes de prolongar o teste. Não há ganho de desempenho garantido: a fragmentação do arquivo, o percurso das páginas, o cache e a carga do HD podem reduzir ou eliminar o benefício. O teste não fornece um percentual confiável de conclusão do `checking_stage`, que engloba mais de uma operação.

Se o teste demonstrar ganho pelo contador do importador, é possível repetir o comando com `--seconds 3600`, por até uma hora. O padrão permanece em 60 segundos. As janelas e o uso de buffers continuam limitados; uma duração maior não aumenta o tamanho da região antecipada por ciclo. O auxiliar pode terminar antes do prazo ao detectar mudança de direção, alteração do arquivo ou término do processo. Continue acompanhando o terminal original para ver a etapa da importação.

No primeiro teste no HD do usuário, o importador passou de aproximadamente 1 MiB/s para 80,452 MiB/s durante 60 segundos, lendo 5.062.070.272 bytes. O auxiliar leu 5.075.107.840 bytes e confirmou a direção decrescente. Isso demonstra ganho naquele intervalo, não garante a mesma taxa nas etapas seguintes nem fornece uma previsão de término.

O auxiliar confere a identidade do processo e do arquivo para evitar seguir um PID ou descritor reutilizado. Interrompe o trabalho quando detecta alteração no banco, término do processo ou mudança sustentada para leituras em ordem crescente. Se não conseguir observar chamadas compatíveis, não força uma varredura completa do arquivo. Nenhum conteúdo dos registros é exibido.
