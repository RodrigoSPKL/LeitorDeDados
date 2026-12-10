"""Compact separate postings for exact substring lookup in a static archive.

FTS finds candidate IDs only. Every returned record is read by primary key from
the original file and verified against its complete text and visibility rules.
"""
from bisect import bisect_left
from contextlib import contextmanager
import json
from pathlib import Path
import re
import sqlite3
from threading import Lock
import time
import unicodedata

from .acervo_browser import (AcervoBrowser, AcervoBrowserTimeout, AcervoBrowserUnavailable,
                             MAX_ID, PREVIEW_CHARS, SEARCH_DEADLINE_MARGIN, _integer)
from .acervo_diagnostics import _identity, _real
from .acervo_visibility import hidden_record_reason


APPLICATION_ID = 0x4C444153
VERSION = "1"
NUMERIC_GRAM = 9
MAX_NUMERIC_TERMS = 100000
MAX_NUMERIC_WINDOWS = 400000
MAX_CANDIDATES = 500
MAX_QUERY_TERMS = 64
QUERY_SECONDS = 5
META_COUNTERS = ("upper_id", "last_id", "scanned_rows", "indexed_rows", "hidden_rows", "gap_rows", "gap_count")
STATES = frozenset(("building", "ready", "partial"))
_NUMBERS = re.compile(r"[0-9]{9,}")
_FTS_SQL = {
    "fts_text": "CREATE VIRTUAL TABLE fts_text USING fts5(body,content='',detail=none,columnsize=0,tokenize='trigram case_sensitive 1')",
    "fts_numeric": "CREATE VIRTUAL TABLE fts_numeric USING fts5(body,content='',detail=none,columnsize=0,tokenize='ascii')",
}
_TABLE_COLUMNS = {
    "meta": {"key": ("TEXT", 1), "value": ("TEXT", 0)},
    "numeric_overflow": {"id": ("INTEGER", 1)},
    "gaps": {"first_id": ("INTEGER", 1), "last_id": ("INTEGER", 0), "reason": ("TEXT", 0)},
}


class AcervoIndexUnavailable(ValueError):
    def __init__(self, reason="unavailable"):
        super().__init__("O indice de pesquisa do acervo nao esta disponivel.")
        self.reason = reason


class AcervoIndexQueryError(ValueError):
    pass


def numeric_terms(text):
    """Return distinct fixed-width digit postings, or None for bounded overflow.

    Overflow records are separately remembered and checked by the reader, so a
    limit never silently discards matches in unusually large numeric payloads.
    """
    if not isinstance(text, str):
        return ""
    terms, windows = set(), 0
    for match in _NUMBERS.finditer(text):
        run = match.group()
        for offset in range(len(run) - NUMERIC_GRAM + 1):
            windows += 1
            if windows > MAX_NUMERIC_WINDOWS:
                return None
            terms.add("n" + run[offset:offset + NUMERIC_GRAM])
            if len(terms) > MAX_NUMERIC_TERMS:
                return None
    return " ".join(sorted(terms))


def create_index_schema(connection, metadata):
    """Create an empty index; the caller owns the atomic creation transaction."""
    connection.execute(f"PRAGMA application_id={APPLICATION_ID}")
    connection.execute("PRAGMA user_version=1")
    connection.execute("CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
    connection.execute("CREATE TABLE numeric_overflow(id INTEGER PRIMARY KEY)")
    connection.execute("CREATE TABLE gaps(first_id INTEGER PRIMARY KEY,last_id INTEGER NOT NULL,reason TEXT NOT NULL)")
    for sql in _FTS_SQL.values():
        connection.execute(sql)
    values = dict(metadata, version=VERSION, unicode_version=unicodedata.unidata_version)
    connection.executemany("INSERT INTO meta VALUES(?,?)", ((str(key), str(value)) for key, value in values.items()))


def read_index_metadata(connection):
    """Validate bounded index metadata without reading documents or postings."""
    if (connection.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID
            or connection.execute("PRAGMA user_version").fetchone()[0] != 1):
        raise AcervoIndexUnavailable("invalid_index")
    if connection.execute("SELECT 1 FROM sqlite_schema WHERE type IN ('view','trigger') LIMIT 1").fetchone():
        raise AcervoIndexUnavailable("invalid_schema")
    for name, columns in _TABLE_COLUMNS.items():
        table = connection.execute("SELECT type,sql FROM sqlite_schema WHERE name=?", (name,)).fetchone()
        if table is None or table[0] != "table" or "WITHOUT ROWID" in table[1].upper():
            raise AcervoIndexUnavailable("invalid_schema")
        actual = {row[1]: (row[2].upper(), row[5]) for row in connection.execute(f"PRAGMA table_info('{name}')")}
        if any(actual.get(key) != value for key, value in columns.items()):
            raise AcervoIndexUnavailable("invalid_schema")
    for name, expected in _FTS_SQL.items():
        row = connection.execute("SELECT sql FROM sqlite_schema WHERE name=? AND type='table'", (name,)).fetchone()
        if row is None or row[0] != expected:
            raise AcervoIndexUnavailable("invalid_schema")
    rows = connection.execute("SELECT key,value FROM meta LIMIT 33").fetchall()
    if len(rows) > 32 or any(not isinstance(k, str) or not isinstance(v, str) or len(k) > 64 or len(v) > 16384 for k, v in rows):
        raise AcervoIndexUnavailable("invalid_metadata")
    values = dict(rows)
    if (values.get("version") != VERSION or values.get("unicode_version") != unicodedata.unidata_version
            or values.get("state") not in STATES):
        raise AcervoIndexUnavailable("invalid_metadata")
    for key in META_COUNTERS:
        value = values.get(key, "")
        if not value or not value.isascii() or not value.isdigit() or len(value) > 16 or int(value) > MAX_ID:
            raise AcervoIndexUnavailable("invalid_metadata")
        values[key] = int(value)
    try:
        identity = json.loads(values.get("source_identity", ""))
    except (ValueError, RecursionError):
        raise AcervoIndexUnavailable("invalid_metadata") from None
    if (not isinstance(identity, list) or len(identity) != 4
            or any(type(value) is not int or value < 0 for value in identity)
            or identity[2] < 100 or not values.get("source_path")):
        raise AcervoIndexUnavailable("invalid_metadata")
    values["source_identity"] = identity
    if (values["last_id"] > values["upper_id"]
            or values["scanned_rows"] + values["gap_rows"] != values["last_id"]
            or values["indexed_rows"] + values["hidden_rows"] > values["scanned_rows"]
            or (values["gap_count"] == 0) != (values["gap_rows"] == 0)
            or values["gap_count"] > values["gap_rows"]
            or values["state"] != "building" and values["last_id"] != values["upper_id"]
            or values["state"] == "ready" and values["gap_count"]
            or values["state"] == "partial" and not values["gap_count"]):
        raise AcervoIndexUnavailable("invalid_metadata")
    return values


def _index_summary(metadata):
    return {"state": metadata["state"], **{key: metadata[key] for key in META_COUNTERS}}


def _query(q):
    if not isinstance(q, str) or len(q) > 256 or "\0" in q:
        raise AcervoIndexQueryError("Use de 3 a 256 caracteres na busca do acervo.")
    q = q.strip()
    needle = q.casefold()
    if len(needle) < 3:
        raise AcervoIndexQueryError("Use ao menos 3 caracteres na busca do acervo.")
    numeric = needle.isascii() and needle.isdigit() and len(needle) >= NUMERIC_GRAM
    width = NUMERIC_GRAM if numeric else 3
    terms = list(dict.fromkeys(("n" if numeric else "") + needle[i:i + width] for i in range(len(needle) - width + 1)))
    if len(terms) > MAX_QUERY_TERMS:
        # Any subset of necessary grams remains a complete candidate superset.
        # Keep both ends and evenly spaced terms; original text is still checked.
        terms = [terms[i * (len(terms) - 1) // (MAX_QUERY_TERMS - 1)] for i in range(MAX_QUERY_TERMS)]
    expression = " AND ".join('"' + term.replace('"', '""') + '"' for term in terms)
    return q, needle, "fts_numeric" if numeric else "fts_text", expression


class AcervoSearchIndex:
    def __init__(self, source_database, index_path, *, browser=None):
        self.browser = browser if browser is not None else AcervoBrowser(source_database)
        self.index_path = Path(index_path).absolute()
        self._pin = None
        self._lock = Lock()

    def _guard_index(self):
        try:
            path = _real(self.index_path)
            identity = _identity(path)
            with self._lock:
                if self._pin is not None and identity[:2] != self._pin:
                    raise AcervoIndexUnavailable("index_changed")
            return path, identity[:2]
        except FileNotFoundError:
            raise AcervoIndexUnavailable("missing") from None
        except (OSError, ValueError) as error:
            if isinstance(error, AcervoIndexUnavailable):
                raise
            raise AcervoIndexUnavailable() from None

    @contextmanager
    def _connection(self, deadline):
        path, before = self._guard_index()
        connection = None
        try:
            connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, isolation_level=None, timeout=1)
            connection.execute("PRAGMA query_only=ON")
            connection.execute("PRAGMA trusted_schema=OFF")
            connection.execute("PRAGMA mmap_size=0")
            connection.execute("PRAGMA cache_size=-16384")
            connection.set_progress_handler(lambda: time.monotonic() >= deadline, 100)
            connection.execute("BEGIN")
            metadata = read_index_metadata(connection)
            source_path, source_identity = self.browser._guard()
            if (Path(metadata["source_path"]) != source_path
                    or metadata["source_identity"] != list(source_identity)):
                raise AcervoIndexUnavailable("stale")
            with self._lock:
                if self._pin is None:
                    self._pin = before
                elif self._pin != before:
                    raise AcervoIndexUnavailable("index_changed")
            yield connection, metadata
            if self._guard_index()[1] != before:
                raise AcervoIndexUnavailable("index_changed")
            if self.browser._guard()[1] != source_identity:
                raise AcervoIndexUnavailable("stale")
        except sqlite3.Error:
            if time.monotonic() >= deadline:
                raise AcervoBrowserTimeout() from None
            raise AcervoIndexUnavailable() from None
        except (OSError, OverflowError, UnicodeError):
            raise AcervoIndexUnavailable() from None
        finally:
            if connection is not None:
                connection.close()

    def status(self):
        try:
            with self._connection(time.monotonic() + QUERY_SECONDS) as (_connection, metadata):
                return _index_summary(metadata)
        except (AcervoIndexUnavailable, AcervoBrowserUnavailable) as error:
            reason = getattr(error, "reason", "unavailable")
            return {"state": reason if reason in {"missing", "stale"} else "unavailable"}

    @staticmethod
    def _candidates(connection, table, expression, after_id, last_id):
        limit = MAX_CANDIDATES + 1
        ids = [row[0] for row in connection.execute(
            f"SELECT rowid FROM {table} WHERE {table} MATCH ? AND rowid>? AND rowid<=? ORDER BY rowid LIMIT ?",
            (expression, after_id, last_id, limit))]
        if table == "fts_numeric":
            overflow = [row[0] for row in connection.execute(
                "SELECT id FROM numeric_overflow WHERE id>? AND id<=? ORDER BY id LIMIT ?", (after_id, last_id, limit))]
            ids = sorted(set(ids).union(overflow))[:limit]
        if any(type(value) is not int or not after_id < value <= last_id for value in ids):
            raise AcervoIndexUnavailable("invalid_posting")
        return ids

    @staticmethod
    def _owner(connection, plan, identifier):
        if plan is not None:
            lots, ends, _total, _upper = plan
            position = bisect_left(ends, identifier)
            if position >= len(lots) or not lots[position][1] <= identifier <= lots[position][2]:
                raise AcervoIndexUnavailable("invalid_posting")
            return lots[position][0]
        rows = connection.execute("SELECT fonte_id FROM lotes WHERE primeiro_id<=? AND ultimo_id>=? LIMIT 2",
                                  (identifier, identifier)).fetchall()
        if len(rows) != 1 or type(rows[0][0]) is not int or rows[0][0] < 1:
            raise AcervoIndexUnavailable("invalid_posting")
        return rows[0][0]

    def search(self, q, after_id=0, limit=25):
        _integer(after_id)
        _integer(limit, 1, 50)
        q, needle, table, expression = _query(q)
        deadline = time.monotonic() + QUERY_SECONDS
        with self._connection(deadline) as (index, metadata):
            candidates = self._candidates(index, table, expression, after_id, metadata["last_id"])
            records, owners, gaps = [], {}, []
            position, last_examined, scanned, hidden, examined = after_id, None, 0, 0, 0
            has_more = scan_limited = False
            if candidates:
                remaining_seconds = deadline - time.monotonic()
                if remaining_seconds <= SEARCH_DEADLINE_MARGIN:
                    raise AcervoBrowserTimeout()
                with self.browser._connection(query_seconds=remaining_seconds) as (source, _settings):
                    plan = self.browser._plan(source)
                    for offset, identifier in enumerate(candidates[:MAX_CANDIDATES]):
                        if time.monotonic() >= deadline - SEARCH_DEADLINE_MARGIN:
                            if examined == 0:
                                raise AcervoBrowserTimeout()
                            has_more = scan_limited = True
                            break
                        owner = self._owner(source, plan, identifier)
                        cursor, corrupt = None, False
                        try:
                            cursor = source.execute(
                                "SELECT id,fonte_id,ordem,substr(tabela_origem,1,256),substr(tipo,1,256),dados,"
                                "COALESCE(length(conteudo),0),conteudo IS NOT NULL FROM registros WHERE id=?", (identifier,))
                            row = cursor.fetchone()
                        except sqlite3.Error as error:
                            if not self.browser._corrupt_error(error):
                                raise
                            corrupt = True
                            position, examined = identifier, examined + 1
                            gaps.append({"from_id": identifier, "to_id": identifier, "reason": "unreadable"})
                            has_more = offset + 1 < len(candidates)
                            scan_limited = has_more
                            break
                        finally:
                            if cursor is not None:
                                try:
                                    cursor.close()
                                except sqlite3.Error as error:
                                    if not corrupt or not self.browser._corrupt_error(error):
                                        raise
                        if (row is None or row[0] != identifier or row[1] != owner
                                or type(row[2]) is not int or not 0 < row[2] <= MAX_ID
                                or not isinstance(row[3], str) or not isinstance(row[4], str)
                                or row[5] is not None and not isinstance(row[5], str)
                                or type(row[6]) is not int or row[6] < 0):
                            raise AcervoIndexUnavailable("invalid_record")
                        data, binary = row[5], row[6]
                        position = last_examined = identifier
                        scanned += 1
                        examined += 1
                        if owner not in owners:
                            owners[owner] = self.browser._source_by_id(source, owner)
                        context = owners[owner]
                        if hidden_record_reason(data, binary, source_rows=context["rows"],
                                                source_format=context["format"], ordinal=row[2],
                                                record_type=row[4], has_binary=bool(row[7])) is not None:
                            hidden += 1
                        elif data is not None and needle in data.casefold():
                            records.append({"id": identifier, "source_id": owner, "ordinal": row[2],
                                            "table": row[3], "type": row[4],
                                            "data_preview": data[:PREVIEW_CHARS],
                                            "text_truncated": len(data) > PREVIEW_CHARS,
                                            "binary_bytes": binary, "source": owners[owner]})
                        if len(records) >= limit or examined >= MAX_CANDIDATES:
                            has_more = offset + 1 < len(candidates)
                            scan_limited = has_more and examined >= MAX_CANDIDATES
                            break
            result = {"records": records, "query": q, "mode": "indexed", "candidate_rows": examined,
                      "scanned_rows": scanned, "skipped_rows": hidden, "skipped_ranges": gaps,
                      "has_more": has_more, "next_after_id": position if has_more else None,
                      "last_examined": last_examined, "cursor_position": position,
                      "upper_id": metadata["upper_id"], "total_records": metadata["upper_id"],
                      "scan_limited": scan_limited, "index": _index_summary(metadata)}
        return result
