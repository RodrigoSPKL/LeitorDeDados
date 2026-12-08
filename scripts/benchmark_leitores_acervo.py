"""Measure reader checkpoints using only generated, temporary CSV/TXT sources.

Database writes are excluded. Payload hashes and a checkpoint persisted to disk
are verified outside the timed runs. Cached small fixtures do not represent the
throughput of a production USB disk or an entire import.
"""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import statistics
import sys
import tempfile
from time import perf_counter
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from leitor_dados import acervo_readers as readers


class _CountedStream:
    def __init__(self, stream):
        self.stream = stream
        self.tell_calls = 0

    def __getattr__(self, name):
        return getattr(self.stream, name)

    def tell(self):
        self.tell_calls += 1
        return self.stream.tell()


def _payload(record):
    return json.dumps([record.tabela, record.tipo, record.dados], ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8") + b"\n"


def _consume(path, kind, deferred, batch_size, *, expected_rows, hashes=False):
    original_stream = readers._text_stream
    proxies = []

    @contextmanager
    def counted(*args, **kwargs):
        with original_stream(*args, **kwargs) as (stream, signature):
            proxy = _CountedStream(stream)
            proxies.append(proxy)
            yield proxy, signature

    requested = [False]
    count = characters = markers = 0
    first = last = saved = final = None
    digest, tail = hashlib.sha256(), hashlib.sha256()
    boundary = min(expected_rows, batch_size)
    started = perf_counter()
    with patch.object(readers, "_text_stream", counted), closing(readers.read_source(
            path, kind=kind, encoding="utf-8",
            checkpoint_requested=(lambda: requested[0]) if deferred else None)) as source:
        for record in source:
            if record.tipo == "controle":
                final = record.checkpoint
                continue
            if record.tipo == "checkpoint":
                saved = saved or record.checkpoint
                markers += 1
                requested[0] = False
                continue
            count += 1
            characters += sum(len(value) for value in record.dados.values())
            if first is None:
                first = record.dados
            last = record.dados
            if hashes:
                encoded = _payload(record)
                digest.update(encoded)
                if count > boundary:
                    tail.update(encoded)
            if count % batch_size == 0:
                if deferred:
                    requested[0] = True
                else:
                    saved = saved or record.checkpoint
    elapsed = perf_counter() - started
    if final is None or not final.get("done") or final["ordinal"] != expected_rows or count != expected_rows:
        raise ValueError("Generated source was not fully read.")
    saved = saved or final
    if saved["ordinal"] != boundary:
        raise ValueError("Checkpoint does not correspond to the expected batch boundary.")
    return {"seconds": elapsed, "tell_calls": sum(proxy.tell_calls for proxy in proxies),
            "markers": markers, "summary": (count, characters, first, last),
            "checkpoint": saved, "payload_sha256": digest.hexdigest(), "tail_sha256": tail.hexdigest()}


def _verify_resume(path, kind, checkpoint, folder, expected_rows, expected_hash):
    saved_path = folder / "checkpoint.json"
    # This happens after the original reader is closed and outside timing.
    with saved_path.open("w", encoding="ascii", newline="\n") as output:
        json.dump(checkpoint, output, ensure_ascii=True)
        output.flush()
        os.fsync(output.fileno())
    if os.name == "posix":
        descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    checkpoint = json.loads(saved_path.read_text(encoding="ascii"))
    count, digest = 0, hashlib.sha256()
    with closing(readers.read_source(path, kind=kind, encoding="utf-8", checkpoint=checkpoint)) as resumed:
        for record in resumed:
            if record.tipo != "controle":
                count += 1
                digest.update(_payload(record))
    if count != expected_rows or digest.hexdigest() != expected_hash:
        raise ValueError("Persisted checkpoint did not resume the expected records.")


def _safe_child(folder, base):
    return (folder.is_absolute() and folder.resolve(strict=True) == folder and folder.parent == base
            and folder != base and folder.is_relative_to(base) and not folder.is_symlink()
            and not getattr(folder, "is_junction", lambda: False)())


@contextmanager
def _workspace(base):
    folder = Path(tempfile.mkdtemp(prefix="leitor-reader-benchmark-", dir=base)).absolute()
    if not _safe_child(folder, base):
        raise ValueError("Temporary workspace is outside the selected base; cleanup refused.")
    try:
        yield folder
    finally:
        # Verify the exact absolute target again before recursive deletion.
        if not _safe_child(folder, base):
            raise ValueError("Temporary workspace changed; cleanup refused.")
        shutil.rmtree(folder)


def benchmark(*, rows=100000, repeats=3, batch_size=10000, directory=None):
    if type(rows) is not int or not 1 <= rows <= 1000000:
        raise ValueError("rows must be between 1 and 1000000.")
    if type(repeats) is not int or not 1 <= repeats <= 10:
        raise ValueError("repeats must be between 1 and 10.")
    if type(batch_size) is not int or not 1 <= batch_size <= 1000000:
        raise ValueError("batch-size must be between 1 and 1000000.")
    base = Path(directory) if directory is not None else Path(tempfile.gettempdir()).resolve(strict=True)
    if (not base.is_absolute() or not base.is_dir() or base.resolve(strict=True) != base
            or base.is_symlink() or getattr(base, "is_junction", lambda: False)()):
        raise ValueError("directory must be an existing absolute directory without links.")
    with _workspace(base) as folder:
        paths = {"csv": folder / "fictitious.csv", "text": folder / "fictitious.txt"}
        for kind, path in paths.items():
            with path.open("w", encoding="utf-8", newline="") as output:
                if kind == "csv":
                    output.write("code|name|note\r\n")
                for number in range(rows):
                    output.write(f"{number:011d}|EXEMPLO FICTÍCIO {number:06d}|row {number:06d}\r\n")
        for kind, path in paths.items():
            with path.open("rb") as source:
                source_hash = hashlib.file_digest(source, "sha256").hexdigest()
            reference = None
            for deferred in (False, True):
                timings, calls, markers = [], [], []
                for _ in range(repeats):
                    result = _consume(path, kind, deferred, batch_size, expected_rows=rows)
                    timings.append(result["seconds"])
                    calls.append(result["tell_calls"])
                    markers.append(result["markers"])
                    if reference is None:
                        reference = result["summary"]
                    if result["summary"] != reference:
                        raise ValueError("Record count, contents or order changed between runs.")
                verified = _consume(path, kind, deferred, batch_size, expected_rows=rows, hashes=True)
                if verified["summary"] != reference:
                    raise ValueError("Validation run differs from timed runs.")
                digest_key = (verified["payload_sha256"], verified["tail_sha256"])
                if not deferred:
                    reference_hashes = digest_key
                elif digest_key != reference_hashes:
                    raise ValueError("Converted record hashes differ between checkpoint modes.")
                _verify_resume(path, kind, verified["checkpoint"], folder,
                               rows - min(rows, batch_size), verified["tail_sha256"])
                with path.open("rb") as source:
                    if hashlib.file_digest(source, "sha256").hexdigest() != source_hash:
                        raise ValueError("Generated source changed during the benchmark.")
                print(json.dumps({"stage": "reader_benchmark", "kind": kind, "rows": rows,
                                  "bytes": path.stat().st_size, "mode": "deferred" if deferred else "per_record",
                                  "batch_rows": batch_size, "repeats": repeats, "seconds": timings,
                                  "median_seconds": statistics.median(timings), "tell_calls": calls,
                                  "checkpoint_markers": markers, "payload_sha256": verified["payload_sha256"],
                                  "first_last_count_verified": True, "resume_after_close_verified": True,
                                  "source_unchanged": True, "hash_validation_outside_timing": True}), flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=100000)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--batch-size", type=int, default=10000)
    parser.add_argument("--directory", type=Path, help="Existing absolute base for an exclusive temporary workspace.")
    options = parser.parse_args(argv)
    try:
        benchmark(rows=options.rows, repeats=options.repeats,
                  batch_size=options.batch_size, directory=options.directory)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Benchmark failed ({type(error).__name__}): {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
