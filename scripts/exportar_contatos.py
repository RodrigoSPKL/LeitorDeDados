"""Export independently filtered contact tables into one portable SQLite."""
import argparse
import errno
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from leitor_dados.contacts_subset import export_contacts
from leitor_dados.sqlite_errors import sqlite_error_details
from scripts.importar_contatos import _ConsoleProgress


def main(argv=None):
    parser = argparse.ArgumentParser(description="Criar um SQLite independente com telefones de um DDD e endereços de uma UF, deduplicados por registro completo.")
    parser.add_argument("--source", required=True, help="Banco de trabalho stage.sqlite já carregado, aberto somente para leitura.")
    parser.add_argument("--output", required=True, help="Novo SQLite fora da pasta da origem; não sobrescreve banco alheio.")
    parser.add_argument("--ddd", default="61", help="DDD exato dos telefones; padrão: 61.")
    parser.add_argument("--uf", default="DF", help="UF exata dos endereços; padrão: DF.")
    parser.add_argument("--batch-ids", type=int, default=100000)
    parser.add_argument("--cache-mib", type=int, default=1024)
    args = parser.parse_args(argv)
    try:
        with _ConsoleProgress() as progress:
            export_contacts(args.source, args.output, ddd=args.ddd, uf=args.uf,
                            batch_ids=args.batch_ids, cache_mib=args.cache_mib,
                            progress=progress)
    except KeyboardInterrupt:
        print("Interrompido. Origem e recorte parcial preservados; repita o mesmo comando para retomar.", file=sys.stderr)
        return 130
    except sqlite3.Error as error:
        details = sqlite_error_details(error)
        code = details["sqlite_errorcode"]
        code = str(code) if code is not None else "desconhecido"
        print(f"Erro SQLite [{details['sqlite_errorname']}; código {code}]. "
              "Origem e trabalho parcial preservados; confira espaço e disco. Preserve os journals.", file=sys.stderr)
        return 1
    except OSError as error:
        name = errno.errorcode.get(error.errno, "desconhecido")
        print(f"Erro de acesso: errno {error.errno} ({name}). Origem preservada.", file=sys.stderr)
        return 1
    except (ValueError, LookupError) as error:
        print(f"Erro: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
