"""Bounded, read-only browsing of archive controls and committed ID ranges.

An accessible page is not an integrity certificate. No indexes, recovery,
integrity scans or writes are performed against the archive database.
"""
from contextlib import contextmanager
from pathlib import Path
import sqlite3
from threading import Lock
import time

from .acervo_diagnostics import _header, _identity, _real, _sidecars
from .acervo_import import APPLICATION_ID


MAX_ID = 2**53 - 1
PREVIEW_CHARS = 8192
MAX_SQLITE_VALUE_BYTES = 64 * 1024**2
MAX_LOTS = 64
QUERY_SECONDS = 5
STATES = frozenset({"importando", "carregado", "movendo", "movido"})
SCHEMA = {
    "configuracao": {"chave": ("TEXT", 1), "valor": ("TEXT", 0)},
    "fontes": {"id": ("INTEGER", 1), "caminho": ("TEXT", 0), "formato": ("TEXT", 0),
               "estado": ("TEXT", 0), "linhas": ("INTEGER", 0), "erro": ("TEXT", 0)},
    "lotes": {"id": ("INTEGER", 1), "fonte_id": ("INTEGER", 0), "primeiro_id": ("INTEGER", 0),
              "ultimo_id": ("INTEGER", 0), "linhas": ("INTEGER", 0)},
    "registros": {"id": ("INTEGER", 1), "fonte_id": ("INTEGER", 0), "ordem": ("INTEGER", 0),
                  "tabela_origem": ("TEXT", 0), "tipo": ("TEXT", 0), "dados": ("TEXT", 0),
                  "conteudo": ("BLOB", 0)},
}


class AcervoBrowserUnavailable(ValueError):
    def __init__(self, reason="unavailable"):
        super().__init__("Este trecho do acervo nao esta disponivel para leitura.")
        self.reason = reason


class AcervoBrowserTimeout(AcervoBrowserUnavailable):
    def __init__(self):
        super().__init__("timeout")


class AcervoSourceNotFound(ValueError):
    pass


def _integer(value, minimum=0, maximum=MAX_ID):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("Identificador ou limite invalido.")
    return value


def _source(row):
    if (type(row["id"]) is not int or not 0 < row["id"] <= MAX_ID
            or type(row["linhas"]) is not int or not 0 <= row["linhas"] <= MAX_ID
            or not isinstance(row["caminho"], str) or not isinstance(row["formato"], str)
            or row["estado"] not in STATES):
        raise AcervoBrowserUnavailable("invalid_metadata")
    return {"id": row["id"], "path": row["caminho"], "format": row["formato"],
            "state": row["estado"], "rows": row["linhas"], "has_error": bool(row["has_error"])}


SOURCE_COLUMNS = ("id,substr(caminho,1,4096) AS caminho,substr(formato,1,32) AS formato,"
                  "estado,linhas,erro IS NOT NULL AS has_error")


class AcervoBrowser:
    def __init__(self, database):
        self.database = Path(database).absolute()
        self._pinned = None
        self._pin_lock = Lock()

    def _guard(self):
        try:
            database = _real(self.database)
            identity = _identity(database)
            if _sidecars(database):
                raise AcervoBrowserUnavailable("sidecar_present")
            with database.open("rb") as stream:
                header = _header(stream.read(100))
            if (header.get("bytes_read") != 100 or not header.get("sqlite_magic")
                    or header.get("application_id") != APPLICATION_ID
                    or (header.get("read_version"), header.get("write_version")) != (1, 1)):
                raise AcervoBrowserUnavailable("invalid_header")
            with self._pin_lock:
                if self._pinned is not None and identity != self._pinned:
                    raise AcervoBrowserUnavailable("database_changed")
            return database, identity
        except FileNotFoundError:
            raise AcervoBrowserUnavailable("missing") from None
        except (OSError, ValueError) as error:
            if isinstance(error, AcervoBrowserUnavailable):
                raise
            raise AcervoBrowserUnavailable() from None

    @contextmanager
    def _connection(self):
        database, before = self._guard()
        connection = None
        deadline = time.monotonic() + QUERY_SECONDS
        try:
            connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True,
                                         isolation_level=None, timeout=1)
            connection.row_factory = sqlite3.Row
            if hasattr(connection, "setlimit"):
                connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_SQLITE_VALUE_BYTES)
            connection.set_progress_handler(lambda: time.monotonic() >= deadline, 100)
            connection.execute("PRAGMA trusted_schema=OFF")
            connection.execute("PRAGMA query_only=ON")
            connection.execute("PRAGMA mmap_size=0")
            connection.execute("PRAGMA cache_size=-8192")
            connection.execute("BEGIN")
            tables = {row["name"]: row for row in connection.execute("PRAGMA main.table_list")
                      if row["schema"] == "main"}
            if connection.execute("SELECT 1 FROM sqlite_schema WHERE type IN ('view','trigger') LIMIT 1").fetchone():
                raise AcervoBrowserUnavailable("invalid_schema")
            for name, columns in SCHEMA.items():
                table = tables.get(name)
                if table is None or table["type"] != "table" or table["wr"]:
                    raise AcervoBrowserUnavailable("invalid_schema")
                actual = {row["name"]: (row["type"].upper(), row["pk"], row["hidden"])
                          for row in connection.execute(f"PRAGMA main.table_xinfo('{name}')")}
                if any(actual.get(column) != (kind, primary, 0)
                       for column, (kind, primary) in columns.items()):
                    raise AcervoBrowserUnavailable("invalid_schema")
            settings = dict(connection.execute("SELECT chave,valor FROM configuracao "
                                                "WHERE chave IN ('formato','geracao','verificada')"))
            if settings.get("formato") != "1":
                raise AcervoBrowserUnavailable("invalid_metadata")
            with self._pin_lock:
                if self._pinned is None:
                    self._pinned = before
                elif self._pinned != before:
                    raise AcervoBrowserUnavailable("database_changed")
            if time.monotonic() >= deadline:
                raise AcervoBrowserTimeout()
            yield connection, settings
            if time.monotonic() >= deadline:
                raise AcervoBrowserTimeout()
            if self._guard()[1] != before:
                raise AcervoBrowserUnavailable("database_changed")
        except sqlite3.Error:
            if time.monotonic() >= deadline:
                raise AcervoBrowserTimeout() from None
            raise AcervoBrowserUnavailable() from None
        except (OSError, OverflowError, UnicodeError):
            raise AcervoBrowserUnavailable() from None
        finally:
            if connection is not None:
                connection.close()

    def status(self):
        try:
            with self._connection() as (connection, settings):
                row = connection.execute("SELECT COUNT(*) AS sources,COALESCE(SUM(linhas),0) AS records FROM fontes").fetchone()
                total_sources, total_records = row["sources"], row["records"]
                if any(type(value) is not int or not 0 <= value <= MAX_ID for value in (total_sources, total_records)):
                    raise AcervoBrowserUnavailable("invalid_metadata")
                generation = settings.get("geracao", "")
                recorded = (isinstance(generation, str) and generation.isascii() and generation.isdigit()
                            and generation == settings.get("verificada"))
                result = {"state": "available", "total_records": total_records, "total_sources": total_sources,
                          "verification": "recorded" if recorded else "unconfirmed"}
            return result
        except AcervoBrowserUnavailable as error:
            return {"state": "missing" if error.reason == "missing" else "unavailable"}

    def sources(self, q="", after_id=0, limit=50):
        _integer(after_id)
        _integer(limit, 1, 100)
        if not isinstance(q, str) or len(q) > 128 or "\0" in q:
            raise ValueError("Filtro de fontes invalido.")
        q = q.strip()
        with self._connection() as (connection, _settings):
            statement = "SELECT " + SOURCE_COLUMNS + " FROM fontes WHERE id>?"
            parameters = [after_id]
            if q:
                escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                source_id = int(q) if q.isascii() and q.isdigit() and int(q) <= MAX_ID else -1
                statement += " AND (id=? OR caminho LIKE ? ESCAPE '\\')"
                parameters.extend((source_id, "%" + escaped + "%"))
            parameters.append(limit + 1)
            entries = [_source(row) for row in connection.execute(statement + " ORDER BY id LIMIT ?", parameters)]
            result = {"sources": entries[:limit], "has_more": len(entries) > limit,
                      "next_after_id": entries[limit - 1]["id"] if len(entries) > limit else None}
        return result

    def records(self, source_id, after_id=0, limit=25):
        _integer(source_id, 1)
        _integer(after_id)
        _integer(limit, 1, 50)
        with self._connection() as (connection, _settings):
            source = connection.execute("SELECT " + SOURCE_COLUMNS + " FROM fontes WHERE id=?", (source_id,)).fetchone()
            if source is None:
                raise AcervoSourceNotFound("Fonte nao encontrada.")
            source = _source(source)
            lots = connection.execute("SELECT primeiro_id,ultimo_id,linhas FROM lotes "
                                      "WHERE fonte_id=? AND ultimo_id>? ORDER BY primeiro_id,id LIMIT ?",
                                      (source_id, after_id, MAX_LOTS + 1)).fetchall()
            if not lots and source["rows"] and after_id == 0:
                raise AcervoBrowserUnavailable("missing_ledger")
            entries, position, previous_end = [], after_id, 0
            for lot in lots[:MAX_LOTS]:
                start, end, count = lot
                if (any(type(value) is not int or not 0 < value <= MAX_ID for value in lot)
                        or start > end or count != end - start + 1 or start <= previous_end):
                    raise AcervoBrowserUnavailable("invalid_ledger")
                previous_end = end
                first_expected = max(start, after_id + 1)
                expected_rows = min(end - first_expected + 1, limit + 1 - len(entries))
                lot_rows = 0
                query = connection.execute(
                    "SELECT id,fonte_id,ordem,substr(tabela_origem,1,256) AS tabela_origem,"
                    "substr(tipo,1,256) AS tipo,substr(dados,1,?) AS preview,"
                    "COALESCE(length(conteudo),0) AS binary_bytes FROM registros "
                    "WHERE id>=? AND id<=? ORDER BY id LIMIT ?",
                    (PREVIEW_CHARS + 1, first_expected, end, limit + 1 - len(entries)))
                for row in query:
                    if (row["fonte_id"] != source_id or type(row["id"]) is not int
                            or row["id"] != first_expected + lot_rows
                            or type(row["ordem"]) is not int or not 0 < row["ordem"] <= MAX_ID
                            or type(row["binary_bytes"]) is not int or row["binary_bytes"] < 0
                            or not isinstance(row["tabela_origem"], str) or not isinstance(row["tipo"], str)
                            or row["preview"] is not None and not isinstance(row["preview"], str)):
                        raise AcervoBrowserUnavailable("invalid_record")
                    lot_rows += 1
                    preview = row["preview"]
                    entries.append({"id": row["id"], "source_id": source_id, "ordinal": row["ordem"],
                                    "table": row["tabela_origem"], "type": row["tipo"],
                                    "data_preview": preview[:PREVIEW_CHARS] if preview is not None else None,
                                    "text_truncated": preview is not None and len(preview) > PREVIEW_CHARS,
                                    "binary_bytes": row["binary_bytes"]})
                if lot_rows != expected_rows:
                    raise AcervoBrowserUnavailable("missing_records")
                if len(entries) > limit:
                    break
                position = max(position, end)
            extra = len(entries) > limit
            limited = not extra and len(lots) > MAX_LOTS
            result = {"source": source, "records": entries[:limit], "has_more": extra or limited,
                      "next_after_id": entries[limit - 1]["id"] if extra else position if limited else None,
                      "scan_limited": limited}
        return result
