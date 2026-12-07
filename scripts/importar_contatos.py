"""Import the two known pipe-delimited exports into physical indexed SQLite tables."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
from time import monotonic

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from leitor_dados.contacts_import import import_contacts
from leitor_dados.sqlite_errors import sqlite_error_details


class _ConsoleProgress:
    """Keep long decoding and SQL phases observable without inventing a percentage."""

    def __init__(self):
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.stage = "starting"
        self.stage_started = self.last_output = monotonic()
        self.thread = threading.Thread(target=self._heartbeat, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self.emit

    def emit(self, event):
        with self.lock:
            now = monotonic()
            if event.get("stage") != self.stage:
                self.stage = event.get("stage", self.stage)
                self.stage_started = now
            self.last_output = now
            print(json.dumps(event, ensure_ascii=True), flush=True)

    def _heartbeat(self):
        while not self.stopped.wait(20):
            with self.lock:
                now = monotonic()
                if now - self.last_output < 20:
                    continue
                print(json.dumps({"stage": "heartbeat", "etapa": self.stage,
                                  "segundos_na_etapa": round(now - self.stage_started, 1),
                                  "pid": os.getpid()}), flush=True)
                self.last_output = now

    def __exit__(self, *unused):
        self.stopped.set()
        self.thread.join()


def main(argv=None):
    parser = argparse.ArgumentParser(description="TELS-Export.csv e ENDS-Export.csv separados por | para tabelas SQLite com índices e deduplicação do registro completo.")
    parser.add_argument("--folder", required=True, help="Pasta extraída que contém diretamente os dois CSVs com cabeçalho.")
    parser.add_argument("--output", required=True, help="Novo arquivo SQLite fora da pasta extraída. As fontes são sempre preservadas.")
    parser.add_argument("--encoding", default="auto", help="auto valida UTF-8/BOM e CP1252; também aceita uma codificação explícita. Padrão: auto.")
    parser.add_argument("--telefones-encoding", help="Codificação somente de telefones; aceita uma fonte ainda vazia ou o mesmo decoder já salvo.")
    parser.add_argument("--enderecos-encoding", help="Codificação somente de endereços, por exemplo utf-8-cp1252 para recuperação de texto misto. Preserva a configuração global e as fontes já carregadas.")
    parser.add_argument("--batch-size", type=int, default=100000, help="Limite de linhas por lote; há também um limite de memória por lote.")
    parser.add_argument("--cache-mib", type=int, default=512, help="Cache SQLite em MiB por conexão. Padrão: 512.")
    parser.add_argument("--full-integrity-check", action="store_true", help="Acrescentar integrity_check completo, potencialmente muito lento no HD. O padrão usa quick_check, hashes, contagens e conferência dos índices.")
    args = parser.parse_args(argv)
    source_encodings = {table: value for table, value in
                        (("telefones", args.telefones_encoding), ("enderecos", args.enderecos_encoding))
                        if value is not None}
    try:
        with _ConsoleProgress() as progress:
            import_contacts(args.folder, args.output, encoding=args.encoding,
                            source_encodings=source_encodings,
                            batch_size=args.batch_size, cache_mib=args.cache_mib,
                            full_check=args.full_integrity_check,
                            progress=progress)
    except KeyboardInterrupt:
        print("Interrompido. CSVs e lotes confirmados preservados; execute o mesmo comando para retomar.", file=sys.stderr)
        return 130
    except sqlite3.Error as error:
        details = sqlite_error_details(error)
        code = details["sqlite_errorcode"]
        code = str(code) if code is not None else "desconhecido"
        hints = {
            "SQLITE_FULL": "Sem espaço ou limite de tamanho atingido no banco ou nos temporários.",
            "SQLITE_IOERR": "Falha de entrada/saída; confira o disco, a montagem e os registros do sistema.",
            "SQLITE_NOMEM": "Falha de alocação de memória.",
            "SQLITE_READONLY": "Uma operação exigiu gravação em destino somente leitura.",
            "SQLITE_CORRUPT": "SQLite detectou inconsistência no banco.",
            "SQLITE_CANTOPEN": "SQLite não conseguiu abrir um arquivo necessário.",
        }
        hint = hints.get(details["sqlite_primaryname"], "Confira o código do erro e a etapa informada no log.")
        print(f"Erro SQLite [{details['sqlite_errorname']}; código {code}]. {hint} "
              "Fontes e trabalho parcial preservados. Não apague arquivos journal/WAL.", file=sys.stderr)
        return 1
    except (OSError, ValueError, LookupError) as error:
        print(f"Erro: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
