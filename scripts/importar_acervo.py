"""Build one append-only SQLite and move verified sources into SALVOS."""
import argparse
import faulthandler
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from leitor_dados.acervo_import import import_archive
from leitor_dados.sqlite_errors import sqlite_error_details
from scripts.importar_contatos import _ConsoleProgress


def main(argv=None):
    if not faulthandler.is_enabled():
        try:
            faulthandler.enable(all_threads=True)
        except (OSError, ValueError, RuntimeError):
            pass  # Some embedded callers do not supply a real stderr descriptor.
    parser = argparse.ArgumentParser(description=(
        "Todos os registros em um SQLite com IDs, sem deduplicacao; fontes conferidas vao para SALVOS."))
    parser.add_argument("--folder", type=Path, default=Path.cwd(), help="Pasta dos dados; padrao: pasta atual.")
    parser.add_argument("--database", type=Path,
                        help="Saida alternativa fora da pasta dos dados; o diretorio externo deve existir.")
    parser.add_argument("--batch-size", type=int, default=50000, help="Registros por lote (padrao 50000).")
    parser.add_argument("--batch-mib", type=int, default=64, help="Limite de payload por lote em MiB (padrao 64).")
    parser.add_argument("--cache-mib", type=int, default=1024, help="Cache SQLite em MiB (padrao 1024).")
    parser.add_argument("--encoding", default="auto", help="auto usa BOM/amostra; ou fixe cp1252, utf-8-sig, utf-8-cp1252 etc.")
    parser.add_argument("--xml-backend", choices=("default", "python"), default="default",
                        help="Backend XLSX fixado para este banco; python mantem a protecao XML e desativa aceleradores no filho.")
    parser.add_argument("--manter-fontes", action="store_true", help="Importar sem mover fontes; pode mover na proxima execucao.")
    args = parser.parse_args(argv)
    try:
        with _ConsoleProgress() as progress:
            report = import_archive(args.folder, database=args.database,
                                    batch_size=args.batch_size, batch_mib=args.batch_mib,
                                    cache_mib=args.cache_mib, encoding=args.encoding,
                                    xml_backend=args.xml_backend,
                                    move_sources=not args.manter_fontes, progress=progress)
        return 0 if report["status"] == "complete" else 1
    except KeyboardInterrupt:
        print("Interrompido. Banco, fontes e SALVOS preservados. Repita o mesmo comando para retomar.", file=sys.stderr)
        return 130
    except sqlite3.Error as error:
        details = sqlite_error_details(error)
        print(f"Erro SQLite [{details['sqlite_errorname']}]. Confira espaco e disco; preserve banco, fontes, SALVOS e journal.",
              file=sys.stderr)
        return 1
    except (OSError, ValueError, LookupError) as error:
        print(f"Erro de importacao ({type(error).__name__}); arquivos preservados.", file=sys.stderr)
        if type(error).__module__.startswith("leitor_dados"):
            print(str(error), file=sys.stderr)
            if getattr(error, "details", None):
                print(json.dumps({"stage": "import_failed", "details": error.details}, ensure_ascii=True), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
