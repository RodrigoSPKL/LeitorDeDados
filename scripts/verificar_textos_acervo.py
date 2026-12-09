"""Diagnostico limitado de CSV/TXT pendentes, sem gravar dados ou checkpoints."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from leitor_dados.acervo_excel_check import technical_error
from leitor_dados.acervo_source_audit import AcervoSourceAuditError
from leitor_dados.acervo_text_check import check_pending_text
from scripts.importar_contatos import _ConsoleProgress


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--max-records", type=int, default=100001)
    parser.add_argument("--max-mib", type=int, default=128)
    args = parser.parse_args(argv)
    try:
        with _ConsoleProgress() as progress:
            report = check_pending_text(args.database, max_records=args.max_records,
                                        max_mib=args.max_mib, progress=progress)
        return 0 if report["status"] == "tails_complete" else 1
    except KeyboardInterrupt:
        print(json.dumps({"stage": "text_check_interrupted"}), file=sys.stderr)
        return 130
    except (OSError, ValueError, LookupError, sqlite3.Error) as error:
        details = technical_error(error)
        if isinstance(error, AcervoSourceAuditError):
            details["reason"] = error.reason
        print(json.dumps({"stage": "text_check_failed", **details}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
