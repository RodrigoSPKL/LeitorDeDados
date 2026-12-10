"""Prepare a resumable search index without changing the archive database."""
import argparse
import errno
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from leitor_dados.acervo_index_build import AcervoIndexBuildError, build_acervo_index
from leitor_dados.sqlite_errors import sqlite_error_details
from scripts.importar_contatos import _ConsoleProgress


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--output", type=Path,
                        help="Padrão: NOME_Pesquisa.sqlite ao lado do banco original.")
    parser.add_argument("--cache-mib", type=int, default=1024)
    parser.add_argument("--batch-size", type=int, default=20000)
    parser.add_argument("--batch-mib", type=int, default=16)
    args = parser.parse_args(argv)
    output = args.output or args.database.with_name(args.database.stem + "_Pesquisa.sqlite")
    try:
        with _ConsoleProgress() as progress:
            build_acervo_index(args.database, output, cache_mib=args.cache_mib,
                               batch_size=args.batch_size, batch_mib=args.batch_mib,
                               progress=progress)
    except KeyboardInterrupt:
        print("Interrompido. Banco original preservado; repita o comando para retomar o índice.", file=sys.stderr)
        return 130
    except sqlite3.Error as error:
        info = sqlite_error_details(error)
        print(f"Erro SQLite [{info['sqlite_errorname']}]. Original e índice parcial preservados.", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"Erro de acesso [{errno.errorcode.get(error.errno, 'desconhecido')}]. Arquivos preservados.", file=sys.stderr)
        return 1
    except (AcervoIndexBuildError, ValueError) as error:
        # Builder errors contain fixed instructions, never source-cell values.
        message = str(error) if isinstance(error, AcervoIndexBuildError) else "Confira caminhos e limites da indexação."
        print(f"Não foi possível indexar. {message}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
