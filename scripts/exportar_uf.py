"""Produce one standalone SQLite for records in the specified 16-field pipe format."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from leitor_dados.uf_subset import export_uf


def main():
    parser = argparse.ArgumentParser(description="Criar um SQLite independente por UF a partir do formato de 16 campos separados por |.")
    parser.add_argument("--source", required=True, help="SQLite consolidado original, aberto somente para leitura.")
    parser.add_argument("--output", required=True, help="Novo SQLite fora da pasta da origem, preferencialmente no SSD.")
    parser.add_argument("--uf", default="DF")
    parser.add_argument("--batch-ids", type=int, default=100000)
    parser.add_argument("--cache-mib", type=int, default=256)
    args = parser.parse_args()
    try:
        export_uf(args.source, args.output, uf=args.uf, batch_ids=args.batch_ids, cache_mib=args.cache_mib,
                  progress=lambda event: print(json.dumps(event, ensure_ascii=True), flush=True))
    except KeyboardInterrupt:
        print("Interrompido. A origem permanece intacta; execute o mesmo comando para retomar o parcial.", file=sys.stderr)
        return 130
    except sqlite3.Error:
        print("Erro SQLite. Origem preservada; confira espaço livre e se a origem está parada, sem journal/WAL pendente.", file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(f"Erro: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
