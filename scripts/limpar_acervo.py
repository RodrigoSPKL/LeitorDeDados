"""Create a verified archive copy without auxiliary text and singleton binary sources."""
import argparse
import errno
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from leitor_dados.acervo_clean import AcervoCleanError, clean_acervo
from leitor_dados.sqlite_errors import sqlite_error_details
from scripts.importar_contatos import _ConsoleProgress
from scripts import prefetch_sqlite


class _CleanupProgress:
    """Warm descending verification reads on Linux; verification is mandatory."""

    def __init__(self, output, *, prefetch=True):
        self.output = output
        self.enabled = prefetch and prefetch_sqlite._supported_platform()
        self.console = _ConsoleProgress()
        self.stop = threading.Event()
        self.worker = None

    def __enter__(self):
        self.console.__enter__()
        return self.emit

    def _warm(self):
        try:
            while not self.stop.is_set():
                prefetch_sqlite.prefetch(os.getpid(), self.output, seconds=3600,
                                         window_mib=16, stop_event=self.stop)
                if self.stop.wait(0.5):
                    break
        except (OSError, ValueError):
            # Warming is optional. Failure must never skip the SQLite check.
            return

    def emit(self, event):
        self.console.emit(event)
        if event.get("stage") == "verifying_clean_database" and self.enabled and self.worker is None:
            self.worker = threading.Thread(target=self._warm, name="clean-verification-read-ahead", daemon=True)
            self.worker.start()
        elif event.get("stage") in {"clean_complete", "clean_already_complete"}:
            self.stop.set()

    def __exit__(self, *arguments):
        self.stop.set()
        if self.worker is not None:
            self.worker.join(timeout=2)
        self.console.__exit__(*arguments)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--output", type=Path, help="Padrão: NOME_Limpa.sqlite; o original permanece intacto.")
    parser.add_argument("--cache-mib", type=int, default=1024)
    parser.add_argument("--batch-size", type=int, default=20000)
    parser.add_argument("--batch-mib", type=int, default=32)
    parser.add_argument("--sem-prefetch", action="store_true", help="Desativar a leitura antecipada opcional da verificação Linux.")
    args = parser.parse_args(argv)
    output = args.output or args.database.with_name(args.database.stem + "_Limpa.sqlite")
    try:
        with _CleanupProgress(output, prefetch=not args.sem_prefetch) as progress:
            summary = clean_acervo(args.database, output, cache_mib=args.cache_mib,
                                   batch_size=args.batch_size, batch_mib=args.batch_mib,
                                   progress=progress)
        print(json.dumps({"stage": "clean_database_ready", "database": str(output),
                          "state": summary["state"], "registros": summary["kept_rows"]}, ensure_ascii=True))
    except KeyboardInterrupt:
        print("Interrompido. Original e lotes confirmados preservados; repita o comando para retomar.", file=sys.stderr)
        return 130
    except sqlite3.Error as error:
        info = sqlite_error_details(error)
        print(f"Erro SQLite [{info['sqlite_errorname']}]. Original e copia parcial preservados.", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"Erro de acesso [{errno.errorcode.get(error.errno, 'desconhecido')}]. Arquivos preservados.", file=sys.stderr)
        return 1
    except ValueError as error:
        message = str(error) if isinstance(error, AcervoCleanError) else "Confira origem, destino e limites da limpeza."
        print(f"Limpeza nao concluida. {message}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
