"""Revalidate an existing archive index after remounting the same source file."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from leitor_dados.acervo_index_remount import revalidate_acervo_index


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--index', type=Path, required=True)
    parser.add_argument('--aceitar-remontagem', action='store_true',
                        help='Reconhecer que foi remontado o mesmo arquivo, sem substituir ou editar a origem.')
    args = parser.parse_args(argv)
    try:
        result = revalidate_acervo_index(args.database, args.index, accept_remount=args.aceitar_remontagem)
        print(json.dumps(result, ensure_ascii=True))
        return 0
    except (OSError, sqlite3.Error, ValueError) as error:
        message = str(error) if type(error).__name__ == 'AcervoIndexBuildError' else 'Confira arquivos, metadados e journal/WAL; preserve-os.'
        print('Revalidacao recusada. ' + message, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('Interrompido. Preserve o indice e seus arquivos auxiliares.', file=sys.stderr)
        return 130


if __name__ == '__main__':
    raise SystemExit(main())
