"""Inspect SQLite control metadata read-only; full scan requires --check full."""
import argparse
import faulthandler
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from leitor_dados.acervo_diagnostics import diagnose_database
from scripts.importar_contatos import _ConsoleProgress


def main(argv=None):
    if not faulthandler.is_enabled():
        try:
            faulthandler.enable(all_threads=True)
        except (OSError, ValueError, RuntimeError):
            pass
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True, help="SQLite existente; nunca e criado ou modificado.")
    parser.add_argument("--check", choices=("metadata", "full"), default="metadata",
                        help="metadata verifica somente controles; full repete quick_check e pode demorar horas.")
    parser.add_argument("--max-errors", type=int, default=10, help="Limite de mensagens, nao de tempo; padrao 10.")
    parser.add_argument("--output", type=Path, help="Novo JSON privado; padrao em backup/diagnostico-acervo.")
    args = parser.parse_args(argv)
    try:
        with _ConsoleProgress() as progress:
            result = diagnose_database(args.database, check=args.check, max_errors=args.max_errors,
                                       output=args.output, progress=progress)
        return 0 if result["status"] in ("ok", "metadata_checked") else 1
    except KeyboardInterrupt:
        print("Diagnostico interrompido; banco e fontes permanecem sem alteracao.", file=sys.stderr)
        return 130
    except (OSError, ValueError) as error:
        print(f"Falha no diagnostico ({type(error).__name__}); banco e fontes preservados.", file=sys.stderr)
        if type(error).__module__ == "leitor_dados.acervo_diagnostics":
            print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
