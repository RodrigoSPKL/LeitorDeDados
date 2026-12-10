"""Bounded, read-only browsing of archive controls and committed ID ranges.

An accessible page is not an integrity certificate. No indexes, recovery,
integrity scans or writes are performed against the archive database.
"""
from bisect import bisect_right
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import json
from threading import Lock
import time

from .acervo_diagnostics import _header, _identity, _real, _sidecars
from .acervo_import import APPLICATION_ID
from .acervo_visibility import hidden_record_reason


MAX_ID = 2**53 - 1
PREVIEW_CHARS = 8192
MAX_SQLITE_VALUE_BYTES = 64 * 1024**2
MAX_LOTS = 64
QUERY_SECONDS = 5
SEARCH_MAX_ROWS = 2000
GLOBAL_SEARCH_MAX_ROWS = 20000
SEARCH_MAX_INPUT_BYTES = 16 * 1024**2
SEARCH_DEADLINE_MARGIN = 0.25
MAX_CACHED_LOTS = 100000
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
    def __init__(self, database, *, search_index=None):
        self.database = Path(database).absolute()
        self.search_index = Path(search_index).absolute() if search_index is not None else None
        self._index_reader = None
        self._pinned = None
        self._pin_lock = Lock()
        self._plan_lock = Lock()
        self._global_plan = None
        self._global_cache_disabled = False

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
    def _connection(self, *, budget=None, query_seconds=None):
        database, before = self._guard()
        connection = None
        deadline = time.monotonic() + (QUERY_SECONDS if query_seconds is None else query_seconds)
        if budget is not None:
            budget["deadline"] = deadline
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
                                                "WHERE chave IN ('formato','geracao','verificada','limpeza_politica','limpeza_resumo')"))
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
                if settings.get("limpeza_politica"):
                    raw = settings.get("limpeza_resumo", "")
                    if not isinstance(raw, str) or len(raw) > 8192:
                        raise AcervoBrowserUnavailable("invalid_metadata")
                    try:
                        summary = json.loads(raw)
                    except (ValueError, RecursionError):
                        raise AcervoBrowserUnavailable("invalid_metadata") from None
                    counters = ("source_rows", "processed_rows", "kept_rows", "removed_rows", "empty_rows", "title_rows",
                                "separator_rows", "single_binary_rows", "unreadable_rows", "gap_count", "removed_sources")
                    if (not isinstance(summary, dict) or summary.get("state") not in {"copying", "verifying", "complete", "partial"}
                            or any(type(summary.get(key)) is not int or not 0 <= summary[key] <= MAX_ID for key in counters)
                            or summary["kept_rows"] != total_records):
                        raise AcervoBrowserUnavailable("invalid_metadata")
                    result["cleanup"] = {"state": summary["state"], **{key: summary[key] for key in counters}}
                    if summary["unreadable_rows"]:
                        result["verification"] = "unconfirmed"
            if self.search_index is not None:
                result["search_index"] = self._search_reader().status()
            return result
        except AcervoBrowserUnavailable as error:
            return {"state": "missing" if error.reason == "missing" else "unavailable"}

    def sources(self, q="", after_id=0, limit=50):
        _integer(after_id)
        _integer(limit, 1, 100)
        if not isinstance(q, str) or len(q) > 128 or "\0" in q:
            raise ValueError("Filtro de fontes invalido.")
        q = q.strip()
        budget = {}
        with self._connection(budget=budget) as (connection, _settings):
            statement = "SELECT " + SOURCE_COLUMNS + " FROM fontes WHERE id>?"
            parameters = [after_id]
            if q:
                escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                source_id = int(q) if q.isascii() and q.isdigit() and int(q) <= MAX_ID else -1
                statement += " AND (id=? OR caminho LIKE ? ESCAPE '\\')"
                parameters.extend((source_id, "%" + escaped + "%"))
            # Bound metadata work independently of the visible page size. A
            # page of hidden sources must still have a forward continuation.
            maximum_examined = 200
            parameters.append(maximum_examined + 1)
            rows = connection.execute(statement + " ORDER BY id LIMIT ?", parameters).fetchall()
            entries, position, examined, hidden = [], after_id, 0, 0
            has_more = scan_limited = False
            for row in rows[:maximum_examined]:
                if time.monotonic() >= budget["deadline"] - SEARCH_DEADLINE_MARGIN:
                    if examined == 0:
                        raise AcervoBrowserTimeout()
                    has_more = scan_limited = True
                    break
                source = _source(row)
                omitted = self._hidden_single_block_source(connection, source)
                position, examined = source["id"], examined + 1
                if omitted:
                    hidden += 1
                    continue
                entries.append(source)
                if len(entries) > limit:
                    has_more = True
                    # Keep the visible lookahead for the next request.
                    position = entries[limit - 1]["id"]
                    break
            else:
                if len(rows) > maximum_examined:
                    has_more = scan_limited = True
            result = {"sources": entries[:limit], "has_more": has_more,
                      "next_after_id": position if has_more else None,
                      "scan_limited": scan_limited, "examined_sources": examined,
                      "hidden_sources": hidden}
        return result

    def _hidden_single_block_source(self, connection, source):
        """Hide only a confirmed sole binary descriptor, without reading BLOBs.

        Source controls and the sole lot must be coherent. Unreadable or
        ambiguous record data keeps its source visible; it is never evidence
        that the source can be removed.
        """
        if source["format"] != "binary" or source["rows"] != 1:
            return False
        source_id = source["id"]
        with self._pin_lock:
            cache = getattr(self, "_source_visibility_cache", None)
            if cache is None:
                cache = self._source_visibility_cache = {}
            if source_id in cache:
                return cache[source_id]
        lots = connection.execute(
            "SELECT fonte_id,primeiro_id,ultimo_id,linhas FROM lotes WHERE fonte_id=? ORDER BY id LIMIT 2",
            (source_id,)).fetchall()
        if len(lots) != 1:
            raise AcervoBrowserUnavailable("invalid_ledger")
        owner, first, last, count = self._lot(lots[0])
        if owner != source_id or count != 1 or first != last:
            raise AcervoBrowserUnavailable("invalid_ledger")
        try:
            cursor = connection.execute(
                "SELECT id,fonte_id,ordem,tipo,substr(dados,1,?) AS data_preview,"
                "COALESCE(length(conteudo),0) AS binary_bytes,"
                "conteudo IS NOT NULL AND typeof(conteudo)='blob' AS has_binary "
                "FROM registros WHERE id=? LIMIT 1", (PREVIEW_CHARS + 1, first))
            try:
                row = cursor.fetchone()
            finally:
                cursor.close()
        except (sqlite3.Error, UnicodeError) as error:
            code = getattr(error, "sqlite_errorcode", None)
            if type(code) is int and code & 0xff == sqlite3.SQLITE_INTERRUPT:
                raise
            return False
        if (row is None or type(row["id"]) is not int or row["id"] != first
                or type(row["fonte_id"]) is not int or row["fonte_id"] != source_id):
            return False
        data = row["data_preview"]
        omitted = hidden_record_reason(
            data, row["binary_bytes"], source_rows=1, source_format=source["format"],
            ordinal=row["ordem"], has_binary=bool(row["has_binary"]), record_type=row["tipo"],
            text_truncated=isinstance(data, str) and len(data) > PREVIEW_CHARS) == "single_binary"
        with self._pin_lock:
            if len(cache) < 100000:
                cache[source_id] = omitted
        return omitted

    @staticmethod
    def _query_text(q, *, required=False):
        if not isinstance(q, str) or len(q) > 256 or "\0" in q:
            raise ValueError("Pesquisa de registros invalida.")
        q = q.strip()
        if required and not q:
            raise ValueError("Informe um texto para pesquisar.")
        return q

    def records(self, source_id, after_id=0, limit=25, q=""):
        _integer(source_id, 1)
        _integer(after_id)
        _integer(limit, 1, 50)
        return self._scan(source_id, after_id, limit, self._query_text(q))

    def global_search(self, q, after_id=0, limit=25):
        _integer(after_id)
        _integer(limit, 1, 50)
        query = self._query_text(q, required=True)
        if self.search_index is not None:
            return self._search_reader().search(query, after_id=after_id, limit=limit)
        return self._scan(None, after_id, limit, query)

    def _search_reader(self):
        if self._index_reader is None:
            from .acervo_search_index import AcervoSearchIndex
            self._index_reader = AcervoSearchIndex(self.database, self.search_index, browser=self)
        return self._index_reader

    def index_batch(self, after_id=0, limit=20000, batch_mib=16, seconds=60):
        """Full visible text for a separate resumable index, never an API page.

        The source snapshot closes before the caller writes its index batch.
        Known corrupt lot remainders retain the same explicit gap reporting.
        """
        _integer(after_id)
        _integer(limit, 1, 200000)
        _integer(batch_mib, 1, 256)
        _integer(seconds, 1, 300)
        return self._scan(None, after_id, limit, "", index_build=True,
                          row_limit=limit, byte_limit=batch_mib * 1024**2,
                          query_seconds=seconds)

    def copy_batch(self, after_id=0, limit=20000, batch_mib=32, seconds=60):
        """Read full original rows, including hidden text and binary payloads.

        Only the cleanup writer applies deletion rules. Nothing is truncated or
        suppressed here, and each bounded source snapshot closes before writing.
        """
        _integer(after_id)
        _integer(limit, 1, 200000)
        _integer(batch_mib, 1, 256)
        _integer(seconds, 1, 300)
        return self._scan(None, after_id, limit, "", index_build=True, raw_copy=True,
                          row_limit=limit, byte_limit=batch_mib * 1024**2,
                          query_seconds=seconds)

    @staticmethod
    def _lot(row, *, previous_end=0, global_scan=False):
        owner, start, end, count = tuple(row)
        if (any(type(value) is not int or not 0 < value <= MAX_ID for value in row)
                or start > end or count != end - start + 1 or start <= previous_end
                or global_scan and previous_end and start != previous_end + 1):
            raise AcervoBrowserUnavailable("invalid_ledger")
        return owner, start, end, count

    def _plan(self, connection):
        """Cache small immutable control metadata for this pinned static file."""
        with self._plan_lock:
            if self._global_plan is not None:
                return self._global_plan
            if self._global_cache_disabled:
                return None
            rows = connection.execute(
                "SELECT fonte_id,primeiro_id,ultimo_id,linhas FROM lotes "
                "ORDER BY primeiro_id,id LIMIT ?", (MAX_CACHED_LOTS + 1,)).fetchall()
            if len(rows) > MAX_CACHED_LOTS:
                self._global_cache_disabled = True
                return None
            sources = connection.execute("SELECT id,linhas FROM fontes LIMIT ?", (MAX_CACHED_LOTS + 1,)).fetchall()
            if len(sources) > MAX_CACHED_LOTS:
                self._global_cache_disabled = True
                return None
            counters = {}
            for source_id, count in sources:
                if (type(source_id) is not int or not 0 < source_id <= MAX_ID
                        or type(count) is not int or not 0 <= count <= MAX_ID):
                    raise AcervoBrowserUnavailable("invalid_metadata")
                counters[source_id] = count
            lots, by_source, previous_end = [], {}, 0
            for row in rows:
                lot = self._lot(row, previous_end=previous_end, global_scan=True)
                owner, start, end, count = lot
                if owner not in counters or start != previous_end + 1:
                    raise AcervoBrowserUnavailable("invalid_ledger")
                previous_end = end
                by_source[owner] = by_source.get(owner, 0) + count
                lots.append(lot)
            total_records = sum(counters.values())
            if (total_records > MAX_ID or total_records != previous_end
                    or any(by_source.get(owner, 0) != count for owner, count in counters.items())):
                raise AcervoBrowserUnavailable("invalid_ledger")
            # Publish only a fully built immutable plan, under its own lock.
            self._global_plan = (tuple(lots), tuple(lot[2] for lot in lots), total_records, previous_end)
            return self._global_plan

    def _global_lots(self, connection, after_id):
        plan = self._plan(connection)
        if plan is not None:
            lots, ends, total_records, upper_id = plan
            first = bisect_right(ends, after_id)
            return lots[first:first + MAX_LOTS + 1], total_records, upper_id
        total_records = connection.execute("SELECT COALESCE(SUM(linhas),0) FROM fontes").fetchone()[0]
        upper_id = connection.execute("SELECT COALESCE(MAX(ultimo_id),0) FROM lotes").fetchone()[0]
        if (any(type(value) is not int or not 0 <= value <= MAX_ID for value in (total_records, upper_id))
                or total_records != upper_id):
            raise AcervoBrowserUnavailable("invalid_metadata")
        lots = connection.execute(
            "SELECT fonte_id,primeiro_id,ultimo_id,linhas FROM lotes WHERE ultimo_id>? "
            "ORDER BY primeiro_id,id LIMIT ?", (after_id, MAX_LOTS + 1)).fetchall()
        if (not lots and after_id < upper_id
                or lots and len(lots) <= MAX_LOTS and lots[-1][2] != upper_id):
            raise AcervoBrowserUnavailable("invalid_ledger")
        return lots, total_records, upper_id

    @staticmethod
    def _source_by_id(connection, source_id):
        row = connection.execute("SELECT " + SOURCE_COLUMNS + " FROM fontes WHERE id=?", (source_id,)).fetchone()
        if row is None:
            raise AcervoSourceNotFound("Fonte nao encontrada.")
        return _source(row)

    @staticmethod
    def _corrupt_error(error):
        code = getattr(error, "sqlite_errorcode", None)
        return type(code) is int and code & 0xff == sqlite3.SQLITE_CORRUPT

    def _scan(self, source_id, after_id, limit, q, *, index_build=False, raw_copy=False,
              row_limit=None, byte_limit=None, query_seconds=None):
        """Read bounded committed ranges, filtering hidden rows before matching.

        Global search may skip only a known committed lot's unreadable remainder
        after SQLITE_CORRUPT. It returns that gap explicitly and ends the window;
        the next HTTP request starts a fresh read snapshot. Metadata, file
        identity, timeout and I/O failures are never treated as skippable gaps.
        """
        global_scan = source_id is None
        row_budget = row_limit if row_limit is not None else (GLOBAL_SEARCH_MAX_ROWS if global_scan else SEARCH_MAX_ROWS)
        input_budget = SEARCH_MAX_INPUT_BYTES if byte_limit is None else byte_limit
        budget = {}
        with self._connection(budget=budget, query_seconds=query_seconds) as (connection, _settings):
            source = None if global_scan else self._source_by_id(connection, source_id)
            if global_scan:
                lots, total_records, upper_id = self._global_lots(connection, after_id)
            else:
                lots = connection.execute(
                    "SELECT fonte_id,primeiro_id,ultimo_id,linhas FROM lotes "
                    "WHERE fonte_id=? AND ultimo_id>? ORDER BY primeiro_id,id LIMIT ?",
                    (source_id, after_id, MAX_LOTS + 1)).fetchall()
                if not lots and source["rows"] and after_id == 0:
                    raise AcervoBrowserUnavailable("missing_ledger")
            table_expression = "tabela_origem" if raw_copy else "substr(tabela_origem,1,256)"
            type_expression = "tipo" if raw_copy else "substr(tipo,1,256)"
            extra_columns = ""
            if raw_copy:
                columns = {row["name"]: row["type"].upper() for row in connection.execute("PRAGMA main.table_xinfo('registros')")}
                if "id_original" in columns and columns["id_original"] != "INTEGER":
                    raise AcervoBrowserUnavailable("invalid_schema")
                origin = "id_original" if "id_original" in columns else "id"
                extra_columns = ",conteudo AS full_binary," + origin + " AS source_original_id"
            needle = q.casefold()
            entries, position, previous_end = [], after_id, 0
            scanned_rows, input_bytes, skipped_rows = 0, 0, 0
            skipped_ranges, owners = [], {}
            has_more = scan_limited = stopped = False
            last_examined = None
            for index, row_lot in enumerate(lots[:MAX_LOTS]):
                owner, start, end, count = self._lot(row_lot, previous_end=previous_end, global_scan=global_scan)
                if (not global_scan and owner != source_id
                        or global_scan and start > after_id + 1 and previous_end == 0):
                    raise AcervoBrowserUnavailable("invalid_ledger")
                previous_end = end
                if global_scan and owner not in owners:
                    try:
                        owners[owner] = self._source_by_id(connection, owner)
                    except AcervoSourceNotFound:
                        raise AcervoBrowserUnavailable("invalid_ledger") from None
                first_expected = max(start, after_id + 1)
                expected_rows = min(end - first_expected + 1, row_budget - scanned_rows)
                if expected_rows <= 0:
                    has_more = scan_limited = stopped = True
                    break
                query = None
                lot_rows = 0
                corrupt = False
                try:
                    query = connection.execute(
                        "SELECT id,fonte_id,ordem," + table_expression + " AS tabela_origem,"
                        + type_expression + " AS tipo,dados AS full_data,"
                        "COALESCE(length(conteudo),0) AS binary_bytes,conteudo IS NOT NULL AS has_binary"
                        + extra_columns + " FROM registros "
                        "WHERE id>=? AND id<=? ORDER BY id LIMIT ?", (first_expected, end, expected_rows))
                    while lot_rows < expected_rows:
                        if time.monotonic() >= budget["deadline"] - SEARCH_DEADLINE_MARGIN:
                            if scanned_rows == 0:
                                raise AcervoBrowserTimeout()
                            has_more = scan_limited = stopped = True
                            break
                        row = query.fetchone()
                        if row is None:
                            raise AcervoBrowserUnavailable("missing_records")
                        data = row["full_data"]
                        if (row["fonte_id"] != owner or type(row["id"]) is not int
                                or row["id"] != first_expected + lot_rows
                                or type(row["ordem"]) is not int or not 0 < row["ordem"] <= MAX_ID
                                or type(row["binary_bytes"]) is not int or row["binary_bytes"] < 0
                                or not isinstance(row["tabela_origem"], str) or not isinstance(row["tipo"], str)
                                or data is not None and not isinstance(data, str)):
                            raise AcervoBrowserUnavailable("invalid_record")
                        if raw_copy and (row["full_binary"] is not None and not isinstance(row["full_binary"], bytes)
                                         or type(row["source_original_id"]) is not int
                                         or not 0 < row["source_original_id"] <= MAX_ID):
                            raise AcervoBrowserUnavailable("invalid_record")
                        lot_rows += 1
                        scanned_rows += 1
                        position = last_examined = row["id"]
                        input_bytes += len(data.encode("utf-8")) if data is not None else 0
                        if raw_copy:
                            input_bytes += row["binary_bytes"]
                        context = owners[owner] if global_scan else source
                        hidden = None if raw_copy else hidden_record_reason(
                            data, row["binary_bytes"], source_rows=context["rows"], source_format=context["format"],
                            ordinal=row["ordem"], has_binary=bool(row["has_binary"]), record_type=row["tipo"])
                        if raw_copy:
                            entries.append({"id": row["id"], "source_id": owner, "ordinal": row["ordem"],
                                            "table": row["tabela_origem"], "type": row["tipo"], "data": data,
                                            "content": row["full_binary"], "binary_bytes": row["binary_bytes"],
                                            "id_original": row["source_original_id"]})
                        elif hidden is not None:
                            skipped_rows += 1
                        elif not q or data is not None and needle in data.casefold():
                            if index_build:
                                record = {"id": row["id"], "source_id": owner, "data": data}
                            else:
                                record = {"id": row["id"], "source_id": owner, "ordinal": row["ordem"],
                                          "table": row["tabela_origem"], "type": row["tipo"],
                                          "data_preview": data[:PREVIEW_CHARS] if data is not None else None,
                                          "text_truncated": data is not None and len(data) > PREVIEW_CHARS,
                                          "binary_bytes": row["binary_bytes"]}
                                if global_scan:
                                    record["source"] = owners[owner]
                            entries.append(record)
                        remaining = position < end or index + 1 < len(lots)
                        if len(entries) >= limit:
                            has_more, stopped = remaining, True
                            break
                        if scanned_rows >= row_budget or input_bytes >= input_budget:
                            has_more = scan_limited = remaining
                            stopped = True
                            break
                except (sqlite3.Error, AcervoBrowserUnavailable) as error:
                    invalid_source_row = (index_build and isinstance(error, AcervoBrowserUnavailable)
                                          and error.reason in {"missing_records", "invalid_record"})
                    if not global_scan or not (self._corrupt_error(error) or invalid_source_row):
                        raise
                    corrupt = True
                    skipped_ranges.append({"from_id": max(first_expected, position + 1),
                                           "to_id": end, "reason": "unreadable"})
                    position = end
                    has_more = end < upper_id
                    scan_limited = has_more
                    stopped = True
                finally:
                    if query is not None:
                        try:
                            query.close()
                        except sqlite3.Error as close_error:
                            if not corrupt or not self._corrupt_error(close_error):
                                raise
                if stopped:
                    break
            if not stopped and len(lots) > MAX_LOTS:
                has_more = scan_limited = True
            result = {"records": entries, "has_more": has_more,
                      "next_after_id": position if has_more else None, "scan_limited": scan_limited,
                      "scanned_rows": scanned_rows, "skipped_rows": skipped_rows,
                      "skipped_ranges": skipped_ranges, "query": q,
                      "last_examined": last_examined, "cursor_position": position}
            if global_scan:
                result.update(upper_id=upper_id, total_records=total_records)
            else:
                result["source"] = source
        return result
