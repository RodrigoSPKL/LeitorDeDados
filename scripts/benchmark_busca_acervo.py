"""Compare the old scan and indexed lookup using only fictitious records."""
import argparse
from contextlib import closing
import json
from pathlib import Path
from statistics import median
import sys
import tempfile
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from leitor_dados.acervo_browser import AcervoBrowser
from leitor_dados.acervo_import import _open_database
from leitor_dados.acervo_index_build import build_acervo_index


def run_search(browser, query):
    started = perf_counter()
    cursor, examined, matches = 0, 0, []
    while True:
        page = browser.global_search(query, after_id=cursor)
        examined += page.get("candidate_rows", page["scanned_rows"])
        matches.extend(row["id"] for row in page["records"])
        if not page["has_more"]:
            break
        next_id = page["next_after_id"]
        if next_id <= cursor:
            raise RuntimeError("Search cursor did not advance")
        cursor = next_id
    return {"seconds": perf_counter() - started, "examined": examined, "ids": matches}


def benchmark(work_dir, rows=50000, repeats=3):
    if type(rows) is not int or not 1000 <= rows <= 5000000 or not 1 <= repeats <= 10:
        raise ValueError("Use 1.000 a 5.000.000 de linhas e 1 a 10 repeticoes.")
    work_dir = Path(work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="fictitious-search-", dir=work_dir) as directory:
        root = Path(directory).resolve()
        if not root.is_relative_to(work_dir):
            raise ValueError("Temporary benchmark path escaped its work directory")
        source, index = root / "fictitious.sqlite", root / "fictitious_Pesquisa.sqlite"
        with closing(_open_database(source, root, cache_mib=16, encoding="auto")) as connection:
            connection.execute("BEGIN")
            connection.execute("INSERT INTO fontes(id,caminho,assinatura,formato,estado,linhas) VALUES(1,'fictitious.txt','[]','text','carregado',?)", (rows,))
            def data():
                for number in range(1, rows + 1):
                    # Unassociated artificial numbers; none are linked to people.
                    other = [str(20000000000 + (number * 982451653 + offset * 15485863) % 70000000000)
                             for offset in range(8)]
                    raw = json.dumps({"texto": "FICTITIOUS " + str(10000000000 + number) + " " + " ".join(other)})
                    yield number, 1, number, "", "texto", raw, None
            connection.executemany("INSERT INTO registros VALUES(?,?,?,?,?,?,?)", data())
            connection.executemany("INSERT INTO lotes(fonte_id,primeiro_id,ultimo_id,linhas,checkpoint) VALUES(1,?,?,?,'{}')",
                                   ((first, min(rows, first + 9999), min(10000, rows - first + 1))
                                    for first in range(1, rows + 1, 10000)))
            connection.execute("COMMIT")
        started = perf_counter()
        build_acervo_index(source, index, cache_mib=128)
        build_seconds = perf_counter() - started
        scan, indexed = AcervoBrowser(source), AcervoBrowser(source, search_index=index)
        measurements = []
        for label, query in (("present", str(10000000000 + rows // 2)), ("absent", "99999999999")):
            old, new = [], []
            for _ in range(repeats):
                old.append(run_search(scan, query))
                new.append(run_search(indexed, query))
                if old[-1]["ids"] != new[-1]["ids"]:
                    raise RuntimeError("Indexed and scan results differ")
            measurements.append({"case": label, "matches": len(new[-1]["ids"]),
                                 "scan_rows": old[-1]["examined"], "indexed_candidates": new[-1]["examined"],
                                 "scan_ms_median": round(median(r["seconds"] for r in old) * 1000, 3),
                                 "indexed_ms_median": round(median(r["seconds"] for r in new) * 1000, 3)})
        return {"fictitious_rows": rows, "repeats": repeats, "build_seconds": round(build_seconds, 3),
                "source_bytes": source.stat().st_size, "index_bytes": index.stat().st_size,
                "cases": measurements, "scope": "local synthetic dataset; not a production HDD estimate"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, required=True, help="Pasta para arquivos temporarios ficticios.")
    parser.add_argument("--rows", type=int, default=50000)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args(argv)
    print(json.dumps(benchmark(args.work_dir, args.rows, args.repeats), ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
