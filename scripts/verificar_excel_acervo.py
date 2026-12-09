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
    args = parser.parse_args(argv)
    try:
        with _ConsoleProgress() as progress:
            result = check_pending_excel(args.database, progress=progress)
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
