"""Read-only availability check of tracked originals before rebuilding."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from leitor_dados.acervo_source_audit import audit_sources
from leitor_dados.sqlite_errors import sqlite_error_details
from scripts.importar_contatos import _ConsoleProgress


def main(argv=None):
    parser = argparse.ArgumentParser(description=(
        "Conferir disponibilidade das fontes originais sem ler registros nem alterar o banco."))
    parser.add_argument("--database", required=True, type=Path, help="Banco antigo, fechado, sem WAL/journal.")
    args = parser.parse_args(argv)
    try:
        with _ConsoleProgress() as progress:
            report = audit_sources(args.database, progress=progress)
        return 0 if report["ready_for_fresh_rebuild"] else 1
    except KeyboardInterrupt:
        print("Conferencia interrompida; banco e fontes preservados.", file=sys.stderr)
        return 130
    except (OSError, ValueError, sqlite3.Error) as error:
        details = {"exception": type(error).__name__}
        reason = getattr(error, "reason", None)
        if isinstance(reason, str) and reason.isascii() and reason.replace("_", "").isalnum():
            details["reason"] = reason[:80]
        if isinstance(error, OSError) and type(error.errno) is int:
            details["errno"] = error.errno
        if isinstance(error, sqlite3.Error):
            details.update(sqlite_error_details(error))
        print(json.dumps({"stage": "source_audit_failed", **details}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
