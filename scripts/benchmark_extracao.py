"""Measure flat-folder bookkeeping on generated files, never on an existing acervo."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import ExitStack
import hashlib
import importlib.util
import inspect
import json
import os
from pathlib import Path
import platform
import shutil
import sqlite3
import statistics
import sys
import tempfile
from time import perf_counter
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from leitor_dados import flatten_archives


class BenchmarkError(ValueError):
    pass


def _baseline(path):
    path = Path(path).resolve(strict=True)
    if path.suffix != ".py" or not path.is_file():
        raise BenchmarkError("baseline-module precisa ser uma cópia local conhecida do módulo Python anterior.")
    name = "leitor_dados._benchmark_extracao_baseline"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise BenchmarkError("Não foi possível carregar o módulo anterior.")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    if not callable(getattr(module, "organize_folder", None)):
        raise BenchmarkError("O módulo anterior não fornece organize_folder.")
    return module


def _fixture(root, files, bytes_per_file, collisions):
    expected = Counter()
    for number in range(files):
        if collisions:
            directory, filename = root / f"origem-{number:08d}" / "dados", "registros.txt"
        else:
            directory = root / f"lote-{number // 128:06d}" / "dados"
            filename = f"registro-{number:08d}.txt"
        directory.mkdir(parents=True, exist_ok=True)
        prefix = f"REGISTRO-FICTICIO-{number:08d}\n".encode("ascii")
        data = (prefix + b"x" * bytes_per_file)[:bytes_per_file]
        (directory / filename).write_bytes(data)
        expected[hashlib.sha256(data).hexdigest()] += 1
    return expected


def _check(root, expected, files):
    directories = [path.name for path in root.iterdir() if path.is_dir()]
    if directories != ["backup"]:
        raise BenchmarkError("O benchmark deixou subpastas fora de backup.")
    actual, names = Counter(), []
    fingerprint = hashlib.sha256()
    for path in sorted(root.iterdir(), key=lambda value: value.name):
        if not path.is_file():
            continue
        if path.is_symlink():
            raise BenchmarkError("Um resultado não é um arquivo regular.")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        actual[digest] += 1
        names.append(path.name)
        fingerprint.update(path.name.encode("utf-8"))
        fingerprint.update(bytes.fromhex(digest))
    if actual != expected or len(names) != files or len(set(names)) != files:
        raise BenchmarkError("Quantidade, conteúdo ou nomes divergem no resultado do benchmark.")
    return fingerprint.hexdigest()


def _run(module, root, *, files, bytes_per_file, batch_files, collisions):
    expected = _fixture(root, files, bytes_per_file, collisions)
    counters = Counter()
    policies = set()
    original_connect = sqlite3.connect
    original_iterdir = Path.iterdir
    original_sync = module._sync_directory
    original_publish = module._publish

    def trace(statement):
        compact = " ".join(statement.upper().split())
        operation = compact.partition(" ")[0]
        if operation in {"BEGIN", "COMMIT", "ROLLBACK", "SELECT", "INSERT", "UPDATE"}:
            counters["sql_" + operation.lower()] += 1
        if compact.startswith("PRAGMA SYNCHRONOUS") and "=" in compact:
            policies.add(compact.partition("=")[2].strip())

    def connect(*args, **kwargs):
        result = original_connect(*args, **kwargs)
        result.set_trace_callback(trace)
        return result

    def iterdir(path):
        tracked = path == root
        if tracked:
            counters["root_iterdir_calls"] += 1
        for entry in original_iterdir(path):
            if tracked:
                counters["root_iterdir_entries"] += 1
            yield entry

    def sync(path):
        counters["directory_sync_calls"] += 1
        return original_sync(path)

    def publish(source, destination):
        counters["rename_calls"] += 1
        return original_publish(source, destination)

    def progress(event):
        counters["event_" + event["stage"]] += 1

    options = {"progress": progress}
    supported = "batch_files" in inspect.signature(module.organize_folder).parameters
    if supported:
        options["batch_files"] = batch_files
    elif batch_files != 1:
        raise BenchmarkError("O módulo atual ainda não suporta batch-files; atualize o projeto antes do benchmark.")
    with ExitStack() as stack:
        stack.enter_context(patch.object(sqlite3, "connect", connect))
        stack.enter_context(patch.object(Path, "iterdir", iterdir))
        stack.enter_context(patch.object(module, "_sync_directory", sync))
        stack.enter_context(patch.object(module, "_publish", publish))
        started = perf_counter()
        report = module.organize_folder(root, **options)
        elapsed = perf_counter() - started
    if report.get("status") != "complete" or report.get("failures"):
        raise BenchmarkError("A organização não terminou sem falhas; resultado descartado do benchmark.")
    fingerprint = _check(root, expected, files)
    return {"seconds": round(elapsed, 6), "files_per_second": round(files / elapsed, 2),
            "verified_files": files, "result_fingerprint": fingerprint,
            "synchronous_requested": sorted(policies), "counters": dict(sorted(counters.items()))}


def benchmark(directory, *, files=1000, bytes_per_file=128, runs=3, batch_files=128,
              collisions=False, baseline_module=None):
    if type(files) is not int or not 1 <= files <= 100000:
        raise BenchmarkError("files precisa estar entre 1 e 100000.")
    if type(bytes_per_file) is not int or not 1 <= bytes_per_file <= 1024 * 1024:
        raise BenchmarkError("bytes-per-file precisa estar entre 1 e 1048576.")
    if type(runs) is not int or not 1 <= runs <= 10:
        raise BenchmarkError("runs precisa estar entre 1 e 10.")
    if type(batch_files) is not int or not 2 <= batch_files <= 4096:
        raise BenchmarkError("batch-files precisa estar entre 2 e 4096 para comparar com o lote de um arquivo.")
    if "batch_files" not in inspect.signature(flatten_archives.organize_folder).parameters:
        raise BenchmarkError("O módulo atual ainda não suporta batch-files; atualize o projeto antes do benchmark.")
    base = Path(directory).resolve(strict=True)
    if not base.is_dir():
        raise BenchmarkError("directory precisa ser uma pasta já existente.")
    if shutil.disk_usage(base).free < files * (bytes_per_file + 8192) + 16 * 1024**2:
        raise BenchmarkError("Espaço livre insuficiente para a entrada fictícia e seus metadados.")
    engines = [("batch_1", flatten_archives, 1), (f"batch_{batch_files}", flatten_archives, batch_files)]
    if baseline_module is not None:
        engines.insert(0, ("baseline_module", _baseline(baseline_module), 1))
    results = []
    with tempfile.TemporaryDirectory(prefix="bench-extracao-", dir=base) as temporary:
        owned = Path(temporary).resolve()
        if owned == base or not owned.is_relative_to(base):
            raise BenchmarkError("Pasta temporária fora do diretório escolhido.")
        for repeat in range(runs):
            order = engines if repeat % 2 == 0 else list(reversed(engines))
            for name, module, batch in order:
                with tempfile.TemporaryDirectory(prefix="ensaio-", dir=owned) as run_directory:
                    root = Path(run_directory).resolve() / "PersonasFicticias"
                    root.mkdir()
                    result = _run(module, root, files=files, bytes_per_file=bytes_per_file,
                                  batch_files=batch, collisions=collisions)
                    results.append({"engine": name, "run": repeat + 1, "batch_files": batch, **result})
    if len({result["result_fingerprint"] for result in results}) != 1:
        raise BenchmarkError("Os motores não produziram os mesmos arquivos, nomes e conteúdos.")
    medians = {name: statistics.median(result["seconds"] for result in results if result["engine"] == name)
               for name, _, _ in engines}
    return {"system": platform.system(), "python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
            "phase": "organization_of_generated_uncompressed_files_only", "files": files,
            "bytes_per_file": bytes_per_file, "collisions": collisions,
            "fixture_creation_and_verification_timed": False, "os_cache_dropped": False,
            "sql_trace_enabled": True, "runs": results, "median_seconds": medians,
            "batch_speedup": round(medians["batch_1"] / medians[f"batch_{batch_files}"], 3),
            "baseline_module_speedup": round(medians["baseline_module"] / medians[f"batch_{batch_files}"], 3)
                                       if "baseline_module" in medians else None}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", default=".")
    parser.add_argument("--files", type=int, default=1000)
    parser.add_argument("--bytes-per-file", type=int, default=128)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--batch-files", type=int, default=128)
    parser.add_argument("--collisions", action="store_true")
    parser.add_argument("--baseline-module", type=Path,
                        help="Cópia local conhecida do orquestrador anterior; usa o backend atual.")
    args = parser.parse_args(argv)
    try:
        result = benchmark(args.directory, files=args.files, bytes_per_file=args.bytes_per_file,
                           runs=args.runs, batch_files=args.batch_files, collisions=args.collisions,
                           baseline_module=args.baseline_module)
    except (BenchmarkError, OSError, sqlite3.Error):
        print("Benchmark não concluído. Confira os parâmetros, espaço, permissões e versão do módulo.", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
