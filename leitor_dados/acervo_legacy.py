"""Streaming legacy tables; no source SQL, workbook macros or MDB code is run.

DBF checkpoints address physical records, including deleted records. XLS and MDB
checkpoints address sheet/table and row; MDB must re-export its current table on
resume because mdbtools has no stable random-access row API.
"""
from decimal import Decimal
import base64
import io
import math
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile

from .acervo_types import AcervoReadError, SourceRecord, cell_value, record_data
from .acervo_reader_errors import reader_error_details


MAX_ROW_CHARS = 16 * 1024**2
MDB_RAW_CHUNK = 4 * 1024**2
MDB_BOUND_LIMIT = 199_999  # Conservative guard for mdbtools 1.0.1's 200000-byte buffer.
MDB_NULL = "__LEITOR_SQL_NULL__"
MDB_DELIMITER = "\x1f"


def _checkpoint(kind, checkpoint):
    value = dict(checkpoint or {})
    if value.get("kind", kind) != kind or type(value.get("done", False)) is not bool:
        raise AcervoReadError("Checkpoint do formato legado invalido.")
    for key in ("row", "sheet", "table", "raw_offset"):
        if key in value and (type(value[key]) is not int or not 0 <= value[key] <= 2**63 - 1):
            raise AcervoReadError("Posicao de retomada legada invalida.")
    if kind == "mdb" and value.get("phase", "tables") not in ("tables", "raw"):
        raise AcervoReadError("Fase de retomada MDB invalida.")
    return value


def _control(kind, **values):
    return SourceRecord("", "controle", None, None, {"kind": kind, **values, "done": True})


def check_support(kind):
    try:
        if kind == "dbf":
            import dbfread  # noqa: F401
        elif kind == "xls":
            import xlrd  # noqa: F401
        elif kind == "mdb":
            if not all(shutil.which(tool) for tool in ("mdb-tables", "mdb-export", "mdb-count")):
                raise AcervoReadError("MDB exige mdbtools. No Ubuntu: sudo apt-get install -y mdbtools")
        else:
            raise AcervoReadError("Formato legado desconhecido.")
    except ImportError:
        raise AcervoReadError("Instale requirements-acervo.txt no ambiente virtual para ler DBF/XLS.") from None


def _memo_signature(filename):
    if filename is None:
        return None
    path = Path(filename)
    info = path.lstat()
    if path.is_symlink() or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise AcervoReadError("O memo DBF deve ser arquivo regular, sem links.")
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def _iter_dbf(path, encoding, checkpoint):
    from dbfread import DBF, FieldParser

    class ExactParser(FieldParser):
        def parseN(self, field, raw):
            if b"*" in raw:
                return {"$dbf_numeric_raw_base64": base64.b64encode(raw).decode("ascii")}
            raw = raw.strip()
            if not raw:
                return None
            try:
                return int(raw)
            except ValueError:
                return Decimal(raw.replace(b",", b".").decode("ascii"))

        def parseF(self, field, raw):
            if b"*" in raw:
                return {"$dbf_numeric_raw_base64": base64.b64encode(raw).decode("ascii")}
            raw = raw.strip()
            return Decimal(raw.decode("ascii")) if raw else None

    selected = None if encoding == "auto" else encoding
    table = DBF(str(path), load=False, encoding=selected, char_decode_errors="strict",
                ignorecase=False, ignore_missing_memofile=False, parserclass=ExactParser,
                recfactory=None)
    fields = tuple(table.fields)
    header = table.header
    if (header.headerlen < 33 or not 1 <= header.recordlen <= MAX_ROW_CHARS
            or 1 + sum(field.length for field in fields) != header.recordlen):
        raise AcervoReadError("Largura dos registros DBF invalida ou nao suportada.")
    count = int(header.numrecords)
    start = checkpoint.get("row", 0)
    if start > count or path.stat().st_size < header.headerlen + count * header.recordlen:
        raise AcervoReadError("DBF truncado ou checkpoint fora da fonte.")
    memo = _memo_signature(table.memofilename)
    if "memo" in checkpoint and checkpoint["memo"] != memo:
        raise AcervoReadError("O memo DBF mudou desde a importacao anterior.")
    columns = [field.name for field in fields]
    # dbfread 2.0.7 owns memo decoding; only the fixed-record traversal is ours.
    with path.open("rb") as stream, table._open_memofile() as memofile:
        parser = ExactParser(table, memofile)
        stream.seek(header.headerlen + start * header.recordlen)
        for ordinal in range(start, count):
            raw = stream.read(header.recordlen)
            if len(raw) != header.recordlen or raw[:1] not in (b" ", b"*"):
                raise AcervoReadError("Marcador ou comprimento de registro DBF invalido.")
            offset, values = 1, []
            for field in fields:
                values.append(parser.parse(field, raw[offset:offset + field.length]))
                offset += field.length
            kind = "dbf_excluido" if raw[:1] == b"*" else "dbf"
            yield SourceRecord(path.stem, kind, record_data(columns, values), None,
                               {"kind": "dbf", "row": ordinal + 1, "memo": memo})
        # A stale header must never silently hide additional physical records.
        tail = stream.read(2)
        if tail not in (b"", b"\x1a"):
            raise AcervoReadError("DBF contem dados alem da contagem declarada; fonte preservada.")
    if _memo_signature(table.memofilename) != memo:
        raise AcervoReadError("O memo DBF mudou durante a leitura.")
    yield _control("dbf", row=count, memo=memo)


def _xls_value(cell, workbook, xlrd):
    if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
        return None
    if cell.ctype == xlrd.XL_CELL_DATE:
        try:
            value = xlrd.xldate.xldate_as_datetime(cell.value, workbook.datemode)
        except (OverflowError, xlrd.xldate.XLDateError, ValueError) as error:
            non_finite = isinstance(cell.value, (int, float)) and not math.isfinite(cell.value)
            # Do not conceal a finite ValueError unrelated to xlrd's date rules.
            if isinstance(error, ValueError) and not isinstance(error, xlrd.xldate.XLDateError) and not non_finite:
                raise
            reason = ("non_finite_serial" if non_finite else "serial_out_of_range"
                      if isinstance(error, OverflowError) else "invalid_serial")
            return {"$excel_serial": cell_value(cell.value), "$excel_datemode": workbook.datemode,
                    "$excel_date_unparsed": reason, "$excel_date_error": type(error).__name__}
        return {"$excel_serial": cell.value, "$datetime": value.isoformat()}
    if cell.ctype == xlrd.XL_CELL_ERROR:
        return {"$excel_error": xlrd.error_text_from_code.get(cell.value, str(cell.value))}
    if cell.ctype == xlrd.XL_CELL_BOOLEAN:
        return bool(cell.value)
    return cell_value(cell.value)


def _iter_xls(path, encoding, checkpoint):
    import xlrd
    selected = None if encoding == "auto" else encoding
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as diagnostics:
        workbook = xlrd.open_workbook(str(path), logfile=diagnostics, on_demand=True,
                                      encoding_override=selected, ragged_rows=True)
        try:
            start_sheet, start_row = checkpoint.get("sheet", 0), checkpoint.get("row", 1)
            if start_sheet > workbook.nsheets:
                raise AcervoReadError("Checkpoint XLS fora das abas.")
            for index in range(start_sheet, workbook.nsheets):
                sheet = workbook.sheet_by_index(index)
                try:
                    if not sheet.nrows:
                        continue
                    columns = [_xls_value(cell, workbook, xlrd) for cell in sheet.row(0)]
                    row_start = start_row if index == start_sheet else 1
                    if row_start < 1 or row_start > sheet.nrows:
                        raise AcervoReadError("Checkpoint XLS fora das linhas.")
                    for row_index in range(row_start, sheet.nrows):
                        values = [_xls_value(cell, workbook, xlrd) for cell in sheet.row(row_index)]
                        # Preserve interior blanks and the full header width.
                        values.extend([None] * max(0, len(columns) - len(values)))
                        yield SourceRecord(sheet.name, "xls", record_data(columns, values), None,
                                           {"kind": "xls", "sheet": index, "row": row_index + 1})
                finally:
                    workbook.unload_sheet(index)
            diagnostics.flush()
            diagnostics.seek(0, os.SEEK_END)
            if diagnostics.tell():
                length = diagnostics.tell()
                diagnostics.seek(0)
                warning = diagnostics.read(256)
                reason = ("xls_on_demand_not_supported" if length <= 256 and warning.strip() ==
                          "*** WARNING: on_demand is not supported for this Excel version."
                          else "xls_diagnostics_present")
                failure = AcervoReadError("O leitor XLS emitiu diagnostico; confira a integridade da planilha.")
                failure.details = reader_error_details(failure, reason=reason)
                raise failure
            yield _control("xls", sheet=workbook.nsheets, row=0)
        finally:
            workbook.release_resources()


def _mdb_csv(stream):
    """CSV from mdb-export, retaining quoting so NULL and empty stay distinct."""
    row, fields, quoted, state, chars, skip_lf = [], [], False, "start", 0, False
    for block in iter(lambda: stream.read(64 * 1024), ""):
        for char in block:
            if skip_lf:
                skip_lf = False
                if char == "\n":
                    continue
            chars += 1
            if chars > MAX_ROW_CHARS:
                raise AcervoReadError("Registro exportado do MDB excede 16 MiB.")
            if state == "quoted":
                if char == '"':
                    state = "quote_end"
                else:
                    fields.append(char)
                continue
            if state == "quote_end" and char == '"':
                fields.append('"')
                state = "quoted"
                continue
            if char == MDB_DELIMITER or char in "\r\n":
                row.append(("".join(fields), quoted))
                fields, quoted, state = [], False, "start"
                if char != MDB_DELIMITER:
                    yield row
                    row, chars = [], 0
                    skip_lf = char == "\r"
                continue
            if state == "quote_end":
                raise AcervoReadError("CSV exportado pelo MDB contem aspas ambiguas.")
            if state == "start" and char == '"':
                quoted, state = True, "quoted"
            else:
                if char == '"':
                    raise AcervoReadError("CSV exportado pelo MDB contem aspas em campo nao delimitado.")
                fields.append(char)
                state = "plain"
    if state == "quoted":
        raise AcervoReadError("CSV exportado do MDB terminou dentro de aspas.")
    if row or fields or quoted:
        row.append(("".join(fields), quoted))
        yield row


def _mdb_environment(encoding):
    environment = dict(os.environ)
    environment.update(LC_ALL="C.UTF-8", LANG="C.UTF-8")
    environment.pop("MDB_JET3_CHARSET", None)
    if encoding != "auto":
        environment["MDB_JET3_CHARSET"] = encoding
    return environment


def _mdb_tables(path, environment):
    command = [shutil.which("mdb-tables"), "-d", MDB_DELIMITER, "--", str(path)]
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as diagnostics:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=output, stderr=diagnostics, env=environment)
        if result.returncode or diagnostics.tell() or output.tell() > 4 * 1024**2:
            raise AcervoReadError("Nao foi possivel listar todas as tabelas MDB sem diagnosticos.")
        output.seek(0)
        raw = output.read().decode("utf-8", errors="strict").rstrip("\r\n")
    if not raw:
        return []
    if not raw.endswith(MDB_DELIMITER):
        raise AcervoReadError("Listagem de tabelas MDB incompleta.")
    tables = raw[:-1].split(MDB_DELIMITER)
    if (len(tables) > 10000 or len(set(tables)) != len(tables)
            or any(not name or len(name) > 1024 or any(ord(char) < 32 for char in name) for name in tables)):
        raise AcervoReadError("Nomes ou quantidade de tabelas MDB invalidos.")
    return tables


def _mdb_count(path, table, environment):
    command = [shutil.which("mdb-count"), "--", str(path), table]
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as diagnostics:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=output, stderr=diagnostics, env=environment)
        if result.returncode or diagnostics.tell() or output.tell() > 32:
            raise AcervoReadError("Nao foi possivel conferir a contagem declarada do MDB.")
        output.seek(0)
        value = output.read().strip()
        if not value or not value.isdigit():
            raise AcervoReadError("Contagem declarada do MDB invalida.")
        return int(value)


def _iter_mdb_tables(path, encoding, checkpoint):
    environment = _mdb_environment(encoding)
    tables = _mdb_tables(path, environment)
    if "tables" in checkpoint and checkpoint["tables"] != tables:
        raise AcervoReadError("As tabelas MDB mudaram desde a tentativa anterior.")
    start_table, start_row = checkpoint.get("table", 0), checkpoint.get("row", 0)
    if start_table > len(tables):
        raise AcervoReadError("Checkpoint MDB fora das tabelas.")
    for index in range(start_table, len(tables)):
        table, skip = tables[index], start_row if index == start_table else 0
        expected = _mdb_count(path, table, environment)
        command = [shutil.which("mdb-export"), "-d", MDB_DELIMITER, "-0", MDB_NULL, "-b", "hex",
                   "-D", "%Y-%m-%d", "-T", "%Y-%m-%dT%H:%M:%S", "--", str(path), table]
        with tempfile.TemporaryFile() as diagnostics:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=diagnostics, env=environment)
            try:
                with io.TextIOWrapper(process.stdout, encoding="utf-8", errors="strict", newline="") as stream:
                    reader = _mdb_csv(stream)
                    header = next(reader, None)
                    if header is None:
                        raise AcervoReadError("Exportacao MDB terminou sem cabecalho.")
                    columns = [value for value, _ in header]
                    count = 0
                    for row in reader:
                        count += 1
                        if len(row) != len(columns):
                            raise AcervoReadError("Exportacao MDB diverge da quantidade de colunas.")
                        if any(len(value.encode("utf-8")) >= MDB_BOUND_LIMIT for value, _ in row):
                            raise AcervoReadError("Campo MDB pode ter sido truncado pelo mdbtools; fonte preservada.")
                        if count <= skip:
                            continue
                        # Stable mdbtools releases conflate NULL and empty values
                        # before CSV formatting. Keep that ambiguity explicit;
                        # the following raw phase retains the exact MDB bytes.
                        values = [{"$mdb_null_or_empty": True} if not quoted and value == MDB_NULL else value
                                  for value, quoted in row]
                        yield SourceRecord(table, "mdb", record_data(columns, values), None,
                                           {"kind": "mdb", "phase": "tables", "table": index,
                                            "row": count, "tables": tables})
                    if count < skip:
                        raise AcervoReadError("Checkpoint MDB excede as linhas exportadas.")
                    if count != expected:
                        raise AcervoReadError("A exportacao MDB diverge da contagem declarada; fonte preservada.")
                code = process.wait()
                diagnostics.seek(0, os.SEEK_END)
                if code or diagnostics.tell():
                    raise AcervoReadError(f"Exportacao MDB falhou ou emitiu diagnostico (codigo {code}); fonte preservada.")
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                if process.stdout is not None:
                    process.stdout.close()
    return tables


def _iter_mdb(path, encoding, checkpoint):
    if checkpoint.get("phase") == "raw":
        tables = checkpoint.get("tables")
        if (not isinstance(tables, list) or not all(isinstance(table, str) for table in tables)
                or len(tables) > 10000):
            raise AcervoReadError("Checkpoint dos bytes originais MDB invalido.")
        offset = checkpoint.get("raw_offset", 0)
    else:
        tables = yield from _iter_mdb_tables(path, encoding, checkpoint)
        offset = 0
    size = path.stat().st_size
    if offset > size:
        raise AcervoReadError("Checkpoint dos bytes MDB fora da fonte.")
    with path.open("rb") as stream:
        stream.seek(offset)
        while offset < size or size == 0 and offset == 0:
            data = stream.read(MDB_RAW_CHUNK)
            if not data and size:
                raise AcervoReadError("MDB terminou antes do tamanho declarado.")
            before = offset
            offset += len(data)
            yield SourceRecord("$arquivo_original", "mdb_arquivo_bloco",
                               {"offset": before, "bytes": len(data), "tamanho_arquivo": size}, data,
                               {"kind": "mdb", "phase": "raw", "raw_offset": offset,
                                "table": len(tables), "row": 0, "tables": tables})
            if not size:
                break
    yield _control("mdb", phase="raw", raw_offset=size, table=len(tables), row=0, tables=tables)


def iter_legacy(path, *, kind, encoding="auto", checkpoint=None):
    path = Path(path)
    saved = _checkpoint(kind, checkpoint)
    if kind not in ("dbf", "xls", "mdb"):
        raise AcervoReadError("Formato legado desconhecido.")
    if saved.get("done"):
        yield _control(kind, **{key: value for key, value in saved.items() if key not in ("kind", "done")})
        return
    if kind != "mdb" or saved.get("phase") != "raw":
        check_support(kind)
    try:
        yield from {"dbf": _iter_dbf, "xls": _iter_xls, "mdb": _iter_mdb}[kind](path, encoding, saved)
    except AcervoReadError:
        raise
    except Exception as error:
        # Library exceptions can contain actual cells or source row values.
        failure = AcervoReadError(f"Falha ao ler {kind.upper()} ({type(error).__name__}); fonte preservada.")
        failure.details = reader_error_details(error, reason="legacy_unreadable")
        raise failure from None
