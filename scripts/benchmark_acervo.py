"""Compare durable append batches with one durable transaction per fictitious row.

This measures the SQLite write loop only: both paths use the same payloads,
schema, page size, DELETE journal and EXTRA synchronization. It does not read
source formats, verify/move files or predict the speed of a real USB disk.
"""
from contextlib import closing
import argparse
import hashlib
import json
import math
from pathlib import Path
import platform
import sqlite3
import statistics
import tempfile
from time import perf_counter


INSERT = ("INSERT INTO registros(fonte_id,ordem,tabela_origem,tipo,dados,conteudo) "
          "VALUES(?,?,?,?,?,?)")


def _run(path, mode, *, rows, payload_bytes, batch_size, cache_mib):
    commits = 0

    def trace(statement):
        nonlocal commits
        if statement.strip().upper() == "COMMIT":
            commits += 1

    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        connection.execute("PRAGMA page_size=32768")
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA synchronous=EXTRA")
        connection.execute(f"PRAGMA cache_size=-{cache_mib * 1024}")
        connection.execute("CREATE TABLE registros("
                           "id INTEGER PRIMARY KEY,fonte_id INTEGER NOT NULL,ordem INTEGER NOT NULL,"
                           "tabela_origem TEXT,tipo TEXT NOT NULL,dados TEXT,conteudo BLOB)")
        connection.set_trace_callback(trace)
        started = perf_counter()
        for first in range(0, rows, batch_size):
            batch = []
            for number in range(first, min(first + batch_size, rows)):
                # Repeated whole payloads must remain repeated rows.
                payload = json.dumps({"codigo": f"FICTICIO-{number // 3:09}", "texto": "x" * payload_bytes},
                                     separators=(",", ":"))
                batch.append((1, number + 1, "exemplo", "registro", payload, None))
            if mode == "per_row_commit":
                for record in batch:
                    connection.execute("BEGIN IMMEDIATE")
                    connection.execute(INSERT, record)
                    connection.execute("COMMIT")
            else:
                connection.execute("BEGIN IMMEDIATE")
                connection.executemany(INSERT, batch)
                connection.execute("COMMIT")
        elapsed = perf_counter() - started
        connection.set_trace_callback(None)
        fingerprint = hashlib.sha256()
        count = 0
        for row_id, ordinal, payload in connection.execute("SELECT id,ordem,dados FROM registros ORDER BY id"):
            if row_id != count + 1 or ordinal != row_id:
                raise ValueError("Sequencia de IDs divergente no benchmark")
            raw = payload.encode("utf-8")
            fingerprint.update(len(raw).to_bytes(8, "little"))
            fingerprint.update(raw)
            count += 1
        if count != rows:
            raise ValueError("O benchmark perdeu ou duplicou ocorrencias")
        expected_commits = rows if mode == "per_row_commit" else math.ceil(rows / batch_size)
        if commits != expected_commits:
            raise ValueError("Contagem de transacoes inesperada no benchmark")
    return {"mode": mode, "seconds": round(elapsed, 6),
            "rows_per_second": round(rows / max(elapsed, 1e-9), 1), "rows": count,
            "commits": commits, "db_bytes": path.stat().st_size, "fingerprint": fingerprint.hexdigest()}


def benchmark(directory, *, rows=5000, payload_bytes=128, batch_size=1000, cache_mib=64, repeats=2):
    if not all(type(value) is int for value in (rows, payload_bytes, batch_size, cache_mib, repeats)):
        raise ValueError("As opcoes do benchmark devem ser inteiros")
    if not 1 <= rows <= 50000 or not 1 <= payload_bytes <= 4096 or not 1 <= repeats <= 5:
        raise ValueError("Use rows 1..50000, payload-bytes 1..4096 e repeats 1..5")
    if not 1 <= batch_size <= 100000 or not 16 <= cache_mib <= 16384:
        raise ValueError("Configuracao de lote/cache invalida")
    base = Path(directory).resolve(strict=True)
    if not base.is_dir():
        raise ValueError("Escolha uma pasta existente para os arquivos temporarios")
    runs = []
    with tempfile.TemporaryDirectory(prefix="bench-acervo-", dir=base) as name:
        owned = Path(name).resolve()
        if owned == base or not owned.is_relative_to(base):
            raise ValueError("Pasta temporaria fora do destino permitido")
        for repeat in range(repeats):
            modes = ("per_row_commit", "batch") if repeat % 2 == 0 else ("batch", "per_row_commit")
            for mode in modes:
                runs.append(_run(owned / f"{mode}-{repeat}.sqlite", mode, rows=rows,
                                 payload_bytes=payload_bytes, batch_size=batch_size, cache_mib=cache_mib))
        if len({run["fingerprint"] for run in runs}) != 1:
            raise ValueError("Os motores produziram conteudos diferentes")
    medians = {mode: statistics.median(run["seconds"] for run in runs if run["mode"] == mode)
               for mode in ("per_row_commit", "batch")}
    return {"system": platform.system(), "python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
            "rows": rows, "payload_bytes": payload_bytes, "batch_size": batch_size, "cache_mib": cache_mib,
            "page_size": 32768, "journal_mode": "DELETE", "synchronous": "EXTRA", "repeats": repeats,
            "scope": "synthetic SQLite write loop; excludes source reading, final verification and file moves",
            "runs": runs, "median_seconds": medians,
            "speedup": round(medians["per_row_commit"] / max(medians["batch"], 1e-9), 3)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", default=".")
    parser.add_argument("--rows", type=int, default=5000)
    parser.add_argument("--payload-bytes", type=int, default=128)
    parser.add_argument("--batch-size", type=int, default=1000)
    parser.add_argument("--cache-mib", type=int, default=64)
    parser.add_argument("--repeats", type=int, default=2)
    options = parser.parse_args()
    print(json.dumps(benchmark(options.directory, rows=options.rows, payload_bytes=options.payload_bytes,
                               batch_size=options.batch_size, cache_mib=options.cache_mib, repeats=options.repeats),
                     indent=2))
