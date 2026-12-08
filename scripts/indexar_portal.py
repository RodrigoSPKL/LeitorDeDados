"""Prepare a read-only consultation index without changing the unified database."""
import argparse
import errno
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from leitor_dados.portal_search import build_portal_index, PortalError
from leitor_dados.contacts_import import ContactImportError
from leitor_dados.sqlite_errors import sqlite_error_details
from scripts.importar_contatos import _ConsoleProgress


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--cache-mib", type=int, default=1024)
    parser.add_argument("--batch-size", type=int, default=10000)
    args = parser.parse_args(argv)
    try:
        with _ConsoleProgress() as progress:
            build_portal_index(args.database, args.output, cache_mib=args.cache_mib,
                               batch_size=args.batch_size, progress=progress)
    except KeyboardInterrupt:
        print("Interrompido. Base preservada; repita o mesmo comando para retomar o indice.", file=sys.stderr)
        return 130
    except sqlite3.Error as error:
        info = sqlite_error_details(error)
        print(f"Erro SQLite [{info['sqlite_errorname']}]. Base e trabalho parcial preservados.", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"Erro de acesso [{errno.errorcode.get(error.errno, 'desconhecido')}]. Base preservada.", file=sys.stderr)
        return 1
    except (PortalError, ContactImportError) as error:
        print(f"Erro: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
