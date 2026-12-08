"""Extrair compactados recursivamente, preservar backups e reunir arquivos na raiz."""
import argparse
import errno
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from leitor_dados.flatten_archives import FlattenError, organize_folder
from leitor_dados.contacts_import import ContactImportError
from leitor_dados.sqlite_errors import sqlite_error_details
from scripts.importar_contatos import _ConsoleProgress


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folder", type=Path, default=Path.cwd())
    parser.add_argument("--max-depth", type=int, default=32)
    parser.add_argument("--batch-files", type=int, default=128,
                        help="Arquivos por lote de movimentação durável (1 a 4096; padrão 128).")
    parser.add_argument("--verbose-files", action="store_true",
                        help="Exibir cada arquivo movido, além dos resumos por lote.")
    args = parser.parse_args(argv)
    try:
        with _ConsoleProgress() as progress:
            def console_event(event):
                if args.verbose_files or event.get("stage") not in ("file_published", "volume_moved"):
                    progress(event)
            report = organize_folder(args.folder, max_depth=args.max_depth,
                                     batch_files=args.batch_files, progress=console_event)
        return 1 if report["failures"] else 0
    except KeyboardInterrupt:
        print("Interrompido. Preserve backup/extrair-achatar e execute novamente o mesmo comando para retomar.", file=sys.stderr)
        return 130
    except sqlite3.Error as error:
        info = sqlite_error_details(error)
        print(f"Erro de progresso SQLite [{info['sqlite_errorname']}]. Arquivos e progresso preservados.", file=sys.stderr)
        return 1
    except (FlattenError, ContactImportError) as error:
        print(f"Erro: {error}", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"Erro de acesso [{errno.errorcode.get(error.errno, 'desconhecido')}]. Arquivos preservados.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
