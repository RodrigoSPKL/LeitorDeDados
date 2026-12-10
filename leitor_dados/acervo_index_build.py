"""Build a resumable search index without writing to the source archive."""
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import stat
from time import monotonic

from .acervo_browser import AcervoBrowser, MAX_ID
from .acervo_diagnostics import _identity, _real
from .acervo_search_index import (APPLICATION_ID, VERSION, create_index_schema,
                                  numeric_terms, read_index_metadata)
from .contacts_import import _sync_directory


class AcervoIndexBuildError(ValueError):
    pass


def _event(progress, stage, **values):
    if progress:
        progress({"stage": stage, **values})


def _stats(metadata):
    return {key: metadata[key] for key in
            ("state", "last_id", "upper_id", "scanned_rows", "indexed_rows", "hidden_rows", "gap_rows", "gap_count")}


def _positive(value, name, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise AcervoIndexBuildError("Configuracao de indexacao invalida: " + name + ".")


def _separate_namespaces(source, destination):
    # Be conservative about case even on Linux: a mounted exFAT volume may
    # resolve -WAL and -wal to the same file. Reserve every filename SQLite or
    # the builder can create before opening even the writer lease.
    source_files = {str(source).casefold() + suffix
                    for suffix in ("", "-journal", "-wal", "-shm")}
    index_files = {str(destination).casefold() + suffix
                   for suffix in ("", "-journal", "-wal", "-shm", ".build.lock")}
    if source_files.intersection(index_files):
        raise AcervoIndexBuildError("Os arquivos da origem e do indice precisam usar nomes separados.")


def _sidecars(path, *, creating=False):
    for suffix in ("-journal", "-wal", "-shm"):
        candidate = Path(str(path) + suffix)
        if candidate.exists() or candidate.is_symlink():
            if creating:
                raise AcervoIndexBuildError("Ha arquivos auxiliares sem indice correspondente; preserve-os.")
            _real(candidate)
            _identity(candidate)


@contextmanager
def _writer_lock(path):
    """The lease is released by the OS after a crash; the file stays reusable."""
    _real(path)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(descriptor, "r+b") as stream:
        details = os.fstat(stream.fileno())
        current = path.lstat()
        if (not stat.S_ISREG(details.st_mode) or details.st_nlink != 1
                or (details.st_dev, details.st_ino) != (current.st_dev, current.st_ino)):
            raise AcervoIndexBuildError("Reserva de indexacao invalida.")
        if details.st_size == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise AcervoIndexBuildError("Outro processo esta preparando este indice.") from None
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _check_source(metadata, source, identity, upper_id):
    if (metadata.get("version") != VERSION or metadata.get("source_path") != str(source)
            or metadata.get("source_identity") != list(identity)
            or metadata.get("upper_id") != upper_id):
        raise AcervoIndexBuildError("A origem ou o formato mudou; preserve o indice e escolha outro destino.")


def _identify(path):
    _identity(path)
    with path.open("rb") as stream:
        header = stream.read(100)
    if (len(header) != 100 or header[:16] != b"SQLite format 3\0"
            or int.from_bytes(header[68:72], "big") != APPLICATION_ID):
        raise AcervoIndexBuildError("O destino existente pertence a outro banco; nada foi sobrescrito.")


def _open_output(path, metadata, *, cache_mib):
    exists = path.exists()
    _sidecars(path, creating=not exists)
    if exists:
        _identify(path)
        # Validate the marked index and source before opening it writable.
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as check:
            check.execute("PRAGMA trusted_schema=OFF")
            previous = read_index_metadata(check)
            _check_source(previous, Path(metadata["source_path"]), json.loads(metadata["source_identity"]),
                          int(metadata["upper_id"]))
    else:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(descriptor)
    connection = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, isolation_level=None, timeout=30)
    try:
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.execute("PRAGMA mmap_size=0")
        if not exists:
            connection.execute("PRAGMA page_size=32768")
            connection.execute("PRAGMA journal_mode=DELETE")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("BEGIN IMMEDIATE")
            try:
                create_index_schema(connection, metadata)
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            # The main file now has our application marker before WAL is enabled.
            _sync_directory(path.parent)
        else:
            previous = read_index_metadata(connection)
            _check_source(previous, Path(metadata["source_path"]), json.loads(metadata["source_identity"]),
                          int(metadata["upper_id"]))
        mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if mode.lower() != "wal":
            raise AcervoIndexBuildError("Nao foi possivel ativar o journal do indice.")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA wal_autocheckpoint=2048")
        connection.execute(f"PRAGMA cache_size=-{cache_mib * 1024}")
        connection.execute("PRAGMA temp_store=FILE")
        return connection
    except BaseException:
        connection.close()
        raise


def _window(window, previous, upper_id):
    position = window.get("cursor_position")
    scanned, hidden = window.get("scanned_rows"), window.get("skipped_rows")
    if (type(position) is not int or not previous <= position <= upper_id
            or type(scanned) is not int or not 0 <= scanned <= MAX_ID
            or type(hidden) is not int or not 0 <= hidden <= scanned
            or window.get("upper_id") != upper_id
            or window.get("total_records") != upper_id):
        raise AcervoIndexBuildError("O trecho da origem possui controles inconsistentes.")
    ranges, gap_rows, end = [], 0, previous
    for entry in window.get("skipped_ranges", []):
        start, last = entry.get("from_id"), entry.get("to_id")
        if (type(start) is not int or type(last) is not int or not end < start <= last <= position
                or entry.get("reason") != "unreadable"):
            raise AcervoIndexBuildError("O intervalo ilegivel nao possui limites validos.")
        ranges.append((start, last, "unreadable"))
        gap_rows += last - start + 1
        end = last
    if (position - previous != scanned + gap_rows or position == previous and position < upper_id
            or bool(window.get("has_more")) != (position < upper_id)):
        raise AcervoIndexBuildError("A origem nao avancou de forma consistente.")
    records, previous_record = [], previous
    for row in window.get("records", []):
        record_id, data = row.get("id"), row.get("data")
        if (type(record_id) is not int or not previous_record < record_id <= position or "data" not in row
                or data is not None and not isinstance(data, str)
                or any(start <= record_id <= last for start, last, _reason in ranges)):
            raise AcervoIndexBuildError("Registro invalido no trecho da origem.")
        previous_record = record_id
        if data is not None:
            folded = data.casefold()
            if len(folded) >= 3:
                records.append((record_id, folded))
    if len(records) > scanned - hidden:
        raise AcervoIndexBuildError("A contagem do trecho da origem divergiu.")
    return position, scanned, hidden, ranges, gap_rows, records


def build_acervo_index(database, output, *, cache_mib=1024, batch_size=20000,
                       batch_mib=16, progress=None):
    """Resume atomically committed postings; a finished index is never rebuilt."""
    _positive(cache_mib, "cache-mib", 65536)
    _positive(batch_size, "batch-size", 200000)
    _positive(batch_mib, "batch-mib", 256)
    source, destination = _real(Path(database).absolute()), _real(Path(output).absolute())
    _separate_namespaces(source, destination)
    browser = AcervoBrowser(source)
    with browser._connection() as (connection, _settings):
        _lots, total_records, upper_id = browser._global_lots(connection, 0)
    identity = browser._guard()[1]
    destination.parent.mkdir(parents=True, exist_ok=True)
    _real(destination)
    metadata = {"version": VERSION, "source_path": str(source),
                "source_identity": json.dumps(list(identity), separators=(",", ":")),
                "upper_id": str(upper_id), "last_id": "0", "scanned_rows": "0",
                "indexed_rows": "0", "hidden_rows": "0", "gap_rows": "0",
                "gap_count": "0", "state": "building"}
    started = monotonic()
    with _writer_lock(Path(str(destination) + ".build.lock")), \
            closing(_open_output(destination, metadata, cache_mib=cache_mib)) as connection:
        current = read_index_metadata(connection)
        _check_source(current, source, identity, upper_id)
        initial_scanned = current["scanned_rows"]
        _event(progress, "index_starting", **_stats(current))
        if current["state"] in {"ready", "partial"}:
            browser._guard()
            _event(progress, "index_already_complete", **_stats(current))
            return _stats(current)
        while True:
            window = browser.index_batch(after_id=current["last_id"], limit=batch_size,
                                          batch_mib=batch_mib, seconds=60)
            position, scanned, hidden, ranges, gap_rows, records = _window(window, current["last_id"], upper_id)
            updated = dict(current, last_id=position, scanned_rows=current["scanned_rows"] + scanned,
                           indexed_rows=current["indexed_rows"] + len(records),
                           hidden_rows=current["hidden_rows"] + hidden,
                           gap_rows=current["gap_rows"] + gap_rows,
                           gap_count=current["gap_count"] + len(ranges))
            updated["state"] = ("partial" if updated["gap_count"] else "ready") if position == upper_id else "building"
            connection.execute("BEGIN IMMEDIATE")
            try:
                for record_id, folded in records:
                    connection.execute("INSERT INTO fts_text(rowid,body) VALUES(?,?)", (record_id, folded))
                    terms = numeric_terms(folded)
                    if terms is None:
                        connection.execute("INSERT INTO numeric_overflow VALUES(?)", (record_id,))
                    elif terms:
                        connection.execute("INSERT INTO fts_numeric(rowid,body) VALUES(?,?)", (record_id, terms))
                connection.executemany("INSERT INTO gaps VALUES(?,?,?)", ranges)
                connection.executemany("UPDATE meta SET value=? WHERE key=?", (
                    (str(updated[key]), key) for key in
                    ("last_id", "scanned_rows", "indexed_rows", "hidden_rows", "gap_rows", "gap_count", "state")))
                browser._guard()
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            current = updated
            elapsed = monotonic() - started
            _event(progress, "index_rows_committed", **_stats(current),
                   percentual_ids=round(position * 100 / upper_id, 4) if upper_id else 100.0,
                   linhas_por_segundo=round((current["scanned_rows"] - initial_scanned) / max(elapsed, 0.001), 1),
                   segundos=round(elapsed, 1))
            if current["state"] != "building":
                break
        # Normal autocheckpoints keep the index queryable during preparation.
        # No whole-index OPTIMIZE or source integrity sweep is hidden here.
        _event(progress, "index_complete", **_stats(current))
        return _stats(current)
