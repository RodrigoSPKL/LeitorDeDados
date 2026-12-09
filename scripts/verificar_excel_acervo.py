"""Read whole pending Excel files without writing records or moving sources."""
import argparse
import faulthandler
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from leitor_dados.acervo_excel_check import check_pending_excel, technical_error
from scripts.importar_contatos import _ConsoleProgress


def main(argv=None):
    if not faulthandler.is_enabled():
        try:
            faulthandler.enable(all_threads=True)
        except (OSError, ValueError, RuntimeError):
            pass
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True,
                        help="Banco original existente; somente os controles sao consultados.")
    parser.add_argument("--source-id", type=int, action="append",
                        help="Verificar somente este ID Excel pendente; pode repetir a opcao ate 100 vezes.")
    parser.add_argument("--xml-backend", choices=("default", "python"), default="default",
                        help="A/B somente de diagnostico: python desativa o acelerador ElementTree e lxml no filho.")
    parser.add_argument("--private-report", type=Path,
                        help="Salvar diagnostico privado em NOVO JSON fora da pasta dos dados; nunca sobrescreve.")
    args = parser.parse_args(argv)
    try:
        with _ConsoleProgress() as progress:
            result = check_pending_excel(args.database, source_ids=args.source_id,
                                         xml_backend=args.xml_backend, private_report=args.private_report,
                                         progress=progress)
        return 0 if result["status"] == "passed" else 1
    except KeyboardInterrupt:
        print(json.dumps({"stage": "excel_check_interrupted", "status": "interrupted"}), file=sys.stderr)
        return 130
    except (OSError, ValueError, sqlite3.Error) as error:
        print(json.dumps({"stage": "excel_check_failed", "status": "failed", **technical_error(error)}),
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
