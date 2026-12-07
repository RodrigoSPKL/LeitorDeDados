"""Build a physical wide table from the two verified regional databases."""
import argparse
import errno
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from leitor_dados.sqlite_errors import sqlite_error_details
from leitor_dados.unified import unify_databases
from scripts.importar_contatos import _ConsoleProgress


def main(argv=None):
    parser = argparse.ArgumentParser(description="Criar uma terceira base SQLite com tabela fisica unificada por CPF/documento e todas as combinacoes de registros.")
    parser.add_argument("--auxilio", required=True, help="DF.sqlite do recorte de auxilio, aberto somente para leitura.")
    parser.add_argument("--contatos", required=True, help="Contatos_DF.sqlite verificado, aberto somente para leitura.")
    parser.add_argument("--output", required=True, help="Novo arquivo SQLite; preserva as duas bases de origem.")
    parser.add_argument("--planejar", action="store_true", help="Apenas contar o resultado previsto, sem criar o banco de destino.")
    parser.add_argument("--max-rows", type=int, help="Limite opcional de linhas previstas; recusa a criacao se ultrapassado.")
    parser.add_argument("--batch-ids", type=int, default=1000, help="Limite de registros principais por transacao; padrao 1000.")
    parser.add_argument("--cache-mib", type=int, default=1024)
    args = parser.parse_args(argv)
    try:
        with _ConsoleProgress() as progress:
            unify_databases(args.auxilio, args.contatos, args.output,
                            batch_ids=args.batch_ids, cache_mib=args.cache_mib,
                            plan_only=args.planejar, max_rows=args.max_rows,
                            progress=progress)
    except KeyboardInterrupt:
        print("Interrompido. Bases de origem e lotes confirmados preservados; repita o mesmo comando para retomar.", file=sys.stderr)
        return 130
    except sqlite3.Error as error:
        details = sqlite_error_details(error)
        code = details["sqlite_errorcode"]
        code = str(code) if code is not None else "desconhecido"
        print(f"Erro SQLite [{details['sqlite_errorname']}; codigo {code}]. "
              "Origens e trabalho parcial preservados. Confira espaco e disco; preserve os journals.", file=sys.stderr)
        return 1
    except OSError as error:
        name = errno.errorcode.get(error.errno, "desconhecido")
        print(f"Erro de acesso: errno {error.errno} ({name}). Origens preservadas.", file=sys.stderr)
        return 1
    except (ValueError, LookupError) as error:
        print(f"Erro: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
