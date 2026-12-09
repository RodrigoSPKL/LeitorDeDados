"""Bounded readers with checkpoints for the append-only local archive.

Text checkpoints are TextIOWrapper cookies, not guessed byte offsets. SQL and
source code are read as text, never executed. Binary attachments stay binary.
"""
from __future__ import annotations

import codecs
from contextlib import closing, contextmanager
import csv
import os
from pathlib import Path
import sqlite3
import stat

from .acervo_types import AcervoReadError, SourceRecord, cell_value, record_data
from .acervo_reader_errors import reader_error_details, sanitize_worker_error
from .catalog import _CSV_LOCK
from . import mixed_encoding as _mixed_encoding  # Register the explicit mixed codec.


SAMPLE_BYTES = 256 * 1024
TEXT_FRAGMENT = 1024 * 1024
BINARY_CHUNK = 4 * 1024 * 1024
MAX_RECORD_CHARS = 16 * 1024 * 1024
MAX_COLUMNS = 16384


def _signature(path):
    info = path.lstat()
    if (path.is_symlink() or getattr(path, "is_junction", lambda: False)()
            or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise AcervoReadError("A fonte precisa ser um arquivo regular sem links.")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _unchanged(path, before, stream=None):
    if _signature(path) != before:
        raise AcervoReadError("A fonte mudou durante a leitura; arquivo preservado.")
    if stream is not None:
        info = os.fstat(stream.fileno())
        if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != before:
            raise AcervoReadError("A fonte aberta mudou durante a leitura; arquivo preservado.")


def _state(checkpoint, kind):
    state = dict(checkpoint or {})
    if state and state.get("kind") != kind:
        raise AcervoReadError("Checkpoint pertence a outro formato de leitor.")
    state["kind"] = kind
    state.setdefault("ordinal", 0)
    if type(state.get("ordinal", 0)) is not int or state.get("ordinal", 0) < 0:
        raise AcervoReadError("Contador invalido no checkpoint da fonte.")
    if type(state.get("done", False)) is not bool:
        raise AcervoReadError("Estado invalido no checkpoint da fonte.")
    return state


def _control(state):
    return SourceRecord("", "controle", None, None, {**state, "done": True})


def _encoding(path, requested):
    if requested != "auto":
        return codecs.lookup(requested).name
    with path.open("rb") as stream:
        sample = stream.read(SAMPLE_BYTES)
    for marker, selected in ((codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
                             (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16"),
                             (codecs.BOM_UTF8, "utf-8-sig")):
        if sample.startswith(marker):
            return selected
    try:
        # final=False does not mistake a UTF-8 character split by the sample
        # boundary for an invalid file. Later bytes still use strict decoding.
        codecs.getincrementaldecoder("utf-8")().decode(sample, final=False)
        return "utf-8-sig"
    except UnicodeDecodeError:
        try:
            sample.decode("cp1252", errors="strict")
        except UnicodeDecodeError as error:
            raise _decode_failure(error, "cp1252") from error
        return "cp1252"


def _decode_failure(error, selected):
    failure = AcervoReadError("Falha ao ler a fonte (UnicodeDecodeError); arquivo preservado.")
    details = reader_error_details(error)
    failure.details = sanitize_worker_error({**details, "selected_encoding": selected}) or details
    return failure


def _cookie(state):
    value = state.get("cookie", "0")
    if (not isinstance(value, str) or not value or len(value) > 1024
            or any(character not in "0123456789" for character in value)):
        raise AcervoReadError("Cookie de texto invalido no checkpoint.")
    return int(value)


@contextmanager
def _text_stream(path, requested, state):
    before = _signature(path)
    selected = state.get("encoding") or _encoding(path, requested)
    if not isinstance(selected, str):
        raise AcervoReadError("Codificacao invalida no checkpoint.")
    selected = codecs.lookup(selected).name
    if requested != "auto" and selected != codecs.lookup(requested).name:
        raise AcervoReadError("Codificacao diferente da usada no checkpoint; fonte preservada.")
    _unchanged(path, before)
    with path.open("r", encoding=selected, errors="strict", newline="") as stream:
        _unchanged(path, before, stream)
        if state.get("cookie") is not None:
            stream.seek(_cookie(state))
            if stream.buffer.tell() > before[2]:
                raise AcervoReadError("Cookie de texto fora do arquivo.")
        state["encoding"] = selected
        try:
            yield stream, before
        except UnicodeDecodeError as error:
            raise _decode_failure(error, selected) from error


class _CSVLines:
    def __init__(self, stream):
        self.stream = stream
        self.characters = 0

    def __iter__(self):
        return self

    def __next__(self):
        line = self.stream.readline(MAX_RECORD_CHARS + 1)
        if not line:
            raise StopIteration
        self.characters += len(line)
        if self.characters > MAX_RECORD_CHARS:
            raise AcervoReadError("Registro CSV excede o limite de 16 MiB de caracteres; fonte preservada.")
        return line


def _delimiter(stream, path):
    position = stream.tell()
    sample = stream.read(65536)
    stream.seek(position)
    try:
        return csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
    except csv.Error:
        if path.suffix.casefold() == ".tsv":
            return "\t"
        first = sample.splitlines()[0] if sample else ""
        choices = [",", ";", "\t", "|"]
        return max(choices, key=first.count)


def _csv(path, encoding, checkpoint, checkpoint_requested=None):
    state = _state(checkpoint, "csv")
    ordinal = state.get("ordinal", 0)
    with _text_stream(path, encoding, state) as (stream, before), _CSV_LOCK:
        previous_limit = csv.field_size_limit(MAX_RECORD_CHARS)
        try:
            delimiter = state.get("delimiter") or _delimiter(stream, path)
            if not isinstance(delimiter, str) or len(delimiter) != 1:
                raise AcervoReadError("Separador CSV invalido no checkpoint.")
            lines = _CSVLines(stream)
            reader = csv.reader(lines, delimiter=delimiter, strict=True)
            columns = state.get("columns")
            physical_start = state.get("physical_lines", 0)
            if type(physical_start) is not int or physical_start < 0:
                raise AcervoReadError("Contador de linhas CSV invalido no checkpoint.")
            if columns is None:
                columns = next(reader, [])
            if (not isinstance(columns, list) or len(columns) > MAX_COLUMNS
                    or not all(isinstance(column, str) for column in columns)):
                raise AcervoReadError("Cabecalho CSV invalido ou maior que 16384 campos.")
            regular_header = bool(columns) and all(columns) and len(set(columns)) == len(columns)
            state.update(columns=columns, delimiter=delimiter, ordinal=ordinal)
            if checkpoint_requested is None:
                state["cookie"] = str(stream.tell())
            else:
                state.pop("cookie", None)
            while True:
                lines.characters = 0
                row = next(reader, None)
                if row is None:
                    break
                if len(row) > MAX_COLUMNS:
                    raise AcervoReadError("Registro CSV excede 16384 campos; fonte preservada.")
                ordinal += 1
                state.update(ordinal=ordinal, physical_lines=physical_start + reader.line_num)
                if checkpoint_requested is None:
                    state["cookie"] = str(stream.tell())
                regular = regular_header and len(row) == len(columns)
                # csv.reader always returns strings. Avoid recursively testing
                # every scalar or rebuilding the header set for every row.
                data = dict(zip(columns, row)) if regular else {"$colunas": columns, "$valores": row}
                yield SourceRecord("", "registro" if regular else "csv_irregular",
                                   data, None, dict(state))
                if checkpoint_requested is not None and checkpoint_requested():
                    state["cookie"] = str(stream.tell())
                    yield SourceRecord("", "checkpoint", None, None, dict(state))
                    state.pop("cookie", None)
            _unchanged(path, before, stream)
            state["cookie"] = str(stream.tell())
            yield _control(state)
        finally:
            csv.field_size_limit(previous_limit)


def _text(path, encoding, checkpoint, checkpoint_requested=None):
    state = _state(checkpoint, "text")
    ordinal = state.get("ordinal", 0)
    continuing = state.get("fragment_continues", False)
    if type(continuing) is not bool:
        raise AcervoReadError("Estado de fragmentacao invalido no checkpoint.")
    with _text_stream(path, encoding, state) as (stream, before):
        if checkpoint_requested is not None:
            state.pop("cookie", None)
        while True:
            line = stream.readline(TEXT_FRAGMENT)
            if not line:
                break
            # Do not split a CRLF terminator exactly at the bounded read edge.
            if len(line) >= TEXT_FRAGMENT and line.endswith("\r"):
                position = stream.tell()
                following = stream.read(1)
                if following == "\n":
                    line += following
                else:
                    stream.seek(position)
            has_ending = line.endswith(("\r", "\n"))
            text = line[:-2] if line.endswith("\r\n") else line[:-1] if has_ending else line
            fragment = continuing or len(line) >= TEXT_FRAGMENT
            data = {"texto": text}
            if fragment:
                data.update(continuacao=continuing, final_de_linha=has_ending)
            continuing = not has_ending and len(line) >= TEXT_FRAGMENT
            ordinal += 1
            state.update(ordinal=ordinal, fragment_continues=continuing)
            if checkpoint_requested is None:
                state["cookie"] = str(stream.tell())
            yield SourceRecord("", "texto_fragmento" if fragment else "texto", data, None, dict(state))
            if checkpoint_requested is not None and checkpoint_requested():
                state["cookie"] = str(stream.tell())
                yield SourceRecord("", "checkpoint", None, None, dict(state))
                state.pop("cookie", None)
        _unchanged(path, before, stream)
        state["cookie"] = str(stream.tell())
        yield _control(state)


def _binary(path, checkpoint):
    state = _state(checkpoint, "binary")
    before = _signature(path)
    offset = state.get("offset", 0)
    if type(offset) is not int or not 0 <= offset <= before[2]:
        raise AcervoReadError("Posicao binaria fora da fonte.")
    ordinal = state.get("ordinal", 0)
    with path.open("rb") as stream:
        _unchanged(path, before, stream)
        stream.seek(offset)
        while True:
            chunk = stream.read(BINARY_CHUNK)
            if not chunk and (before[2] != 0 or ordinal):
                break
            ordinal += 1
            state.update(offset=stream.tell(), ordinal=ordinal)
            yield SourceRecord("", "arquivo_bloco", {"bloco": ordinal, "bytes": len(chunk)}, chunk, dict(state))
            if not chunk:
                break
        _unchanged(path, before, stream)
        yield _control(state)


def _quoted(value):
    return '"' + value.replace('"', '""') + '"'


def _sqlite(path, checkpoint):
    state = _state(checkpoint, "sqlite")
    before = _signature(path)
    with path.open("rb") as stream:
        header = stream.read(20)
    if header[:16] != b"SQLite format 3\0" or header[18:20] != b"\x01\x01":
        raise AcervoReadError("A fonte SQLite deve estar fechada e em journal_mode=DELETE.")
    if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise AcervoReadError("SQLite com WAL/journal pendente; fonte preservada.")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None)) as source:
        source.execute("PRAGMA trusted_schema=OFF")
        source.execute("PRAGMA query_only=ON")
        source.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_RECORD_CHARS)
        source.execute("BEGIN")
        entries = list(source.execute("PRAGMA main.table_list"))
        if len(entries) > 10000:
            raise AcervoReadError("Fonte SQLite excede 10000 tabelas.")
        user_entries = [entry for entry in entries if not entry[1].startswith("sqlite_") and entry[0] == "main"]
        if any(entry[2] != "table" for entry in user_entries):
            raise AcervoReadError("Fonte SQLite com views/tabelas virtuais; arquivo preservado.")
        tables = sorted(user_entries, key=lambda entry: entry[1])
        table_index = state.get("table_index", 0)
        if type(table_index) is not int or not 0 <= table_index <= len(tables):
            raise AcervoReadError("Tabela invalida no checkpoint SQLite.")
        ordinal = state.get("ordinal", 0)
        for index in range(table_index, len(tables)):
            table = tables[index][1]
            description = list(source.execute(f"PRAGMA table_xinfo({_quoted(table)})"))
            names = {row[1].casefold() for row in description}
            alias = next((name for name in ("_rowid_", "rowid", "oid") if name not in names), None)
            rowid = alias if not tables[index][4] else None
            resumed = index == table_index
            last = state.get("last_rowid") if resumed else None
            skipped = state.get("table_rows", 0) if resumed else 0
            if type(skipped) is not int or skipped < 0 or last is not None and type(last) is not int:
                raise AcervoReadError("Posicao invalida no checkpoint SQLite.")
            if rowid:
                clause = f" WHERE {_quoted(rowid)} > ?" if last is not None else ""
                cursor = source.execute(f"SELECT {_quoted(rowid)},* FROM {_quoted(table)}{clause} ORDER BY {_quoted(rowid)}",
                                        (last,) if last is not None else ())
                columns = [column[0] for column in cursor.description][1:]
            else:
                primary = [row[1] for row in sorted(description, key=lambda row: row[5]) if row[5]]
                order = " ORDER BY " + ",".join(map(_quoted, primary)) if primary else ""
                cursor = source.execute(f"SELECT * FROM {_quoted(table)}{order} LIMIT -1 OFFSET ?", (skipped,))
                columns = [column[0] for column in cursor.description]
            if len(columns) > MAX_COLUMNS:
                raise AcervoReadError("Fonte SQLite excede 16384 campos.")
            for row in cursor:
                skipped += 1
                ordinal += 1
                state.update(table_index=index, table_rows=skipped, ordinal=ordinal,
                             last_rowid=row[0] if rowid else None)
                values = row[1:] if rowid else row
                yield SourceRecord(table, "registro", record_data(columns, values), None, dict(state))
            state.update(table_index=index + 1, table_rows=0, last_rowid=None)
        _unchanged(path, before)
        yield _control(state)


def _xlsx(path, checkpoint):
    from .acervo_xlsx import iter_records
    state = _state(checkpoint, "xlsx")
    before = _signature(path)
    skipped = state.get("ordinal", 0)
    ordinal = 0
    with closing(iter_records(path)) as rows:
        for ordinal, (table, data) in enumerate(rows, start=1):
            if ordinal <= skipped:
                continue
            state["ordinal"] = ordinal
            yield SourceRecord(table, "registro", cell_value(data), None, dict(state))
    if ordinal < skipped:
        raise AcervoReadError("Checkpoint XLSX fora da fonte.")
    _unchanged(path, before)
    yield _control(state)


def read_source(path, *, kind, encoding="auto", checkpoint=None, checkpoint_requested=None):
    """Yield data followed by a control record marking the complete source.

    CSV/text callers may provide a predicate to request checkpoints only after
    they add a record to a batch. Such data records deliberately omit ``cookie``;
    persist them only after receiving a ``checkpoint`` record or final control.
    The predicate is checked before reading the next record, while the source
    stream is still open. Reset the caller's request after handling the marker.
    """
    path = Path(path)
    if checkpoint_requested is not None and not callable(checkpoint_requested):
        raise AcervoReadError("Solicitacao de checkpoint precisa ser uma funcao.")
    state = _state(checkpoint, kind)
    if state.get("done"):
        _signature(path)
        yield _control(state)
        return
    try:
        if kind == "csv":
            yield from _csv(path, encoding, state, checkpoint_requested)
        elif kind == "text":
            yield from _text(path, encoding, state, checkpoint_requested)
        elif kind == "binary":
            yield from _binary(path, state)
        elif kind == "sqlite":
            yield from _sqlite(path, state)
        elif kind == "xlsx":
            yield from _xlsx(path, state)
        elif kind in ("dbf", "xls", "mdb"):
            from .acervo_legacy import iter_legacy
            yield from iter_legacy(path, kind=kind, encoding=encoding, checkpoint=state)
        else:
            raise AcervoReadError("Formato de leitor desconhecido.")
    except AcervoReadError:
        raise
    except (UnicodeError, csv.Error, sqlite3.Error, OSError, ValueError, LookupError, ImportError) as error:
        failure = AcervoReadError(f"Falha ao ler a fonte ({type(error).__name__}); arquivo preservado.")
        details = {"exception": type(error).__name__}
        if isinstance(error, OSError) and error.errno is not None:
            details["errno"] = error.errno
        if isinstance(error, UnicodeDecodeError):
            details.update(encoding=error.encoding, decode_start=error.start, decode_end=error.end)
        failure.details = details
        raise failure from error
