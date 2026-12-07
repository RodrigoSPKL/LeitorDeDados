"""Read-only source validation and bounded planning for the wide unified table.

Planning streams grouped counts from three covering document indexes. It never
loads source payloads or materializes the potentially much larger Cartesian
result. Nonblank keys compare exactly; blank identifiers remain separate rows.
"""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import sqlite3
from time import monotonic

from .contacts_import import (
    APPLICATION_ID as CONTACTS_ID, HEADERS, INDEXES,
    _cleanup_all, _event, _quoted, _regular, _signature, _sql_progress,
)
from .uf_subset import APPLICATION_ID as AUXILIO_ID, FIELDS
from .unified_schema import SOURCE_KEYS, UnifiedError, join_key


ROLES = ("auxilio", "telefones", "enderecos")
TABLES = {"auxilio": "registros_uf", "telefones": "telefones", "enderecos": "enderecos"}
DOCUMENT_INDEXES = {
    "auxilio": "idx_registros_uf_cpf",
    "telefones": "idx_telefones_documento",
    "enderecos": "idx_enderecos_documento",
}


class UnifiedSourceError(UnifiedError):
    """A source is incomplete, changed, unsupported, or inconsistent."""


def _natural(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        return int(value)
    if type(value) is int and value >= 0:
        return value
    raise UnifiedSourceError("Contador de origem invalido; nenhum banco de destino foi criado.")


def _offline(path):
    _regular(path)
    if any(Path(str(path) + suffix).exists() or Path(str(path) + suffix).is_symlink()
           for suffix in ("-journal", "-wal", "-shm")):
        raise UnifiedSourceError("Feche os bancos de origem e preserve seus arquivos journal/WAL/SHM.")


def _descriptor_signature(stream):
    value = os.fstat(stream.fileno())
    return [value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns]


def _schema(connection):
    entries = {row[1]: row for row in connection.execute("PRAGMA main.table_list") if row[0] == "main"}
    if any(row[2] in {"view", "virtual", "shadow"} for row in entries.values()):
        raise UnifiedSourceError("A origem nao pode conter views ou tabelas virtuais.")
    if connection.execute("SELECT 1 FROM main.sqlite_schema WHERE type='trigger' LIMIT 1").fetchone():
        raise UnifiedSourceError("A origem nao pode conter triggers.")
    return entries


def _table(connection, entries, name, expected):
    entry = entries.get(name)
    actual = [(row[1], row[2].upper(), row[3], row[5], row[6])
              for row in connection.execute(f"PRAGMA main.table_xinfo({_quoted(name)})")]
    if entry is None or entry[2] != "table" or entry[4] != 0 or actual != expected:
        raise UnifiedSourceError("Uma tabela de origem nao possui o esquema fisico esperado.")


def _index(connection, table, name, columns, unique=False):
    entry = next((row for row in connection.execute(f"PRAGMA main.index_list({_quoted(table)})")
                  if row[1] == name), None)
    actual = [(row[2], row[3], row[4])
              for row in connection.execute(f"PRAGMA main.index_xinfo({_quoted(name)})") if row[5]]
    if (entry is None or bool(entry[2]) != unique or entry[4] != 0
            or actual != [(column, 0, "BINARY") for column in columns]):
        raise UnifiedSourceError("A origem precisa dos indices completos com comparacao BINARY.")


def _positive_rowids(connection, table, identifier="rowid"):
    table_sql, key_sql = _quoted(table), _quoted(identifier)
    first = connection.execute(f"SELECT {key_sql} FROM {table_sql} ORDER BY {key_sql} LIMIT 1").fetchone()
    last = connection.execute(f"SELECT {key_sql} FROM {table_sql} ORDER BY {key_sql} DESC LIMIT 1").fetchone()
    if first is not None and (type(first[0]) is not int or first[0] < 1
                              or last is None or type(last[0]) is not int or last[0] < first[0]):
        raise UnifiedSourceError("A origem contem identificadores internos fora do formato esperado.")


def _logical_filename(value):
    if (not isinstance(value, str) or not value or "\x00" in value
            or PurePosixPath(value).is_absolute() or PureWindowsPath(value).is_absolute()
            or PureWindowsPath(value).drive or ".." in PurePosixPath(value).parts
            or ".." in PureWindowsPath(value).parts):
        raise UnifiedSourceError("A origem do auxilio precisa identificar seus arquivos por caminhos relativos.")
    return value


class UnifiedSources:
    """Bind two closed databases to read transactions for planning and copying.

    ``connections`` and ``paths`` have keys ``auxilio``/``contatos``. ``counts``
    uses the three record roles. ``identity`` contains only hashed paths, file
    signatures and format/count metadata, suitable for the destination ledger.
    """

    def __init__(self, auxilio, contatos):
        self.paths = {"auxilio": Path(auxilio).absolute(), "contatos": Path(contatos).absolute()}
        self.connections = {}
        self.counts = {}
        self.identity = {}
        self.fontes = {}
        self._handles = {}
        self._signatures = {}
        self._active = False

    def __enter__(self):
        if self._active:
            raise UnifiedSourceError("Os bancos de origem ja estao abertos.")
        try:
            if self.paths["auxilio"] == self.paths["contatos"]:
                raise UnifiedSourceError("Escolha arquivos distintos para auxilio e contatos.")
            for name, path in self.paths.items():
                if path != path.resolve(strict=True):
                    raise UnifiedSourceError("Use caminhos reais de origem, sem links ou componentes '..'.")
                _offline(path)
                signature = _signature(path)
                stream = path.open("rb")
                self._handles[name] = stream
                if _descriptor_signature(stream) != signature:
                    raise UnifiedSourceError("O banco de origem mudou antes de iniciar a leitura.")
                header = stream.read(100)
                expected_id = AUXILIO_ID if name == "auxilio" else CONTACTS_ID
                if (header[:16] != b"SQLite format 3\0" or header[18:20] != b"\x01\x01"
                        or int.from_bytes(header[68:72], "big") != expected_id):
                    raise UnifiedSourceError("A origem precisa ser um banco final fechado do formato esperado, sem WAL.")
                self._signatures[name] = signature
                connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, isolation_level=None)
                self.connections[name] = connection
                connection.execute("PRAGMA query_only=ON")
                connection.execute("PRAGMA trusted_schema=OFF")
                connection.execute("PRAGMA cache_size=-65536")
                connection.execute("BEGIN")
                if (connection.execute("PRAGMA application_id").fetchone()[0] != expected_id
                        or connection.execute("PRAGMA journal_mode").fetchone()[0].casefold() != "delete"
                        or connection.execute("PRAGMA encoding").fetchone()[0] != "UTF-8"):
                    raise UnifiedSourceError("Banco de origem fora do formato final DELETE esperado.")
                entries = _schema(connection)
                if name == "auxilio":
                    self._validate_auxilio(connection, entries)
                else:
                    self._validate_contacts(connection, entries)
                self.identity[name] = {
                    "path_sha256": hashlib.sha256(str(path).encode("utf-8")).hexdigest(),
                    "signature": list(signature), "application_id": expected_id, "formato": "1",
                    "rows": {"auxilio": self.counts["auxilio"]}
                            if name == "auxilio" else {role: self.counts[role] for role in HEADERS},
                }
            self._active = True
            self.assert_unchanged()
            return self
        except BaseException as error:
            self._close(error)
            raise

    def _validate_auxilio(self, connection, entries):
        _table(connection, entries, "registros_uf", [
            ("id", "INTEGER", 0, 1, 0), ("hash", "BLOB", 1, 0, 0),
            ("fonte_id", "INTEGER", 1, 0, 0), ("tabela_origem", "TEXT", 0, 0, 0),
            ("dados_original", "TEXT", 1, 0, 0),
            *((name, "TEXT", 1, 0, 0) for name in FIELDS),
        ])
        _table(connection, entries, "configuracao", [
            ("chave", "TEXT", 0, 1, 0), ("valor", "TEXT", 1, 0, 0),
        ])
        _table(connection, entries, "fontes", [
            ("id", "INTEGER", 0, 1, 0), ("arquivo", "TEXT", 1, 0, 0),
        ])
        meta = dict(connection.execute("SELECT chave,valor FROM configuracao"))
        if (meta.get("formato") != "1" or meta.get("estado") != "concluido"
                or not isinstance(meta.get("uf"), str) or re.fullmatch(r"[A-Z]{2}", meta["uf"]) is None):
            raise UnifiedSourceError("O recorte de auxilio precisa estar concluido no formato esperado.")
        self.counts["auxilio"] = _natural(meta.get("registros"))
        _index(connection, "registros_uf", DOCUMENT_INDEXES["auxilio"], ("cpf",))
        _index(connection, "registros_uf", "idx_registros_uf_hash", ("hash",), unique=True)
        _positive_rowids(connection, "registros_uf", "id")
        self.fontes = {}
        for source_id, filename in connection.execute("SELECT id,arquivo FROM fontes"):
            if type(source_id) is not int or source_id < 1:
                raise UnifiedSourceError("Identificador de arquivo de origem do auxilio invalido.")
            self.fontes[source_id] = _logical_filename(filename)

    def _validate_contacts(self, connection, entries):
        for table, columns in HEADERS.items():
            _table(connection, entries, table, [("hash", "BLOB", 1, 0, 0)]
                   + [(name, "TEXT", 1, 0, 0) for name in columns])
            _positive_rowids(connection, table)
        _table(connection, entries, "_contatos_meta", [
            ("chave", "TEXT", 0, 1, 0), ("valor", "TEXT", 1, 0, 0),
        ])
        _table(connection, entries, "_contatos_tabelas", [
            ("tabela", "TEXT", 0, 1, 0), ("linhas_origem", "INTEGER", 1, 0, 0),
            ("linhas", "INTEGER", 1, 0, 0), ("duplicadas", "INTEGER", 1, 0, 0),
        ])
        meta = dict(connection.execute("SELECT chave,valor FROM _contatos_meta"))
        if meta.get("formato") != "1" or meta.get("kind") != "final" or meta.get("estado") != "verified":
            raise UnifiedSourceError("Os contatos precisam ser um banco final verificado.")
        rows = list(connection.execute("SELECT tabela,linhas_origem,linhas,duplicadas FROM _contatos_tabelas"))
        if {row[0] for row in rows} != set(HEADERS) or len(rows) != len(HEADERS):
            raise UnifiedSourceError("Contadores de tabelas de contatos incompletos.")
        for table, source_rows, count, duplicates in rows:
            source_rows, count, duplicates = map(_natural, (source_rows, count, duplicates))
            if source_rows != count + duplicates or meta.get("table:" + table) != "complete":
                raise UnifiedSourceError("Contadores de contatos inconsistentes com a carga concluida.")
            self.counts[table] = count
        for table, name, columns, unique in INDEXES:
            if meta.get("index:" + name) != "complete":
                raise UnifiedSourceError("A criacao dos indices dos contatos ainda nao foi concluida.")
            _index(connection, table, name, columns, unique)

    def assert_unchanged(self):
        if not self._active:
            raise UnifiedSourceError("Abra as origens antes de consultar seu estado.")
        for name, path in self.paths.items():
            _offline(path)
            if (not self.connections[name].in_transaction
                    or _signature(path) != self._signatures[name]
                    or _descriptor_signature(self._handles[name]) != self._signatures[name]):
                raise UnifiedSourceError("Um banco de origem mudou; a unificacao foi interrompida.")

    def _groups(self, role, totals, blanks):
        connection = self.connections["auxilio" if role == "auxilio" else "contatos"]
        key, table, index = SOURCE_KEYS[role], TABLES[role], DOCUMENT_INDEXES[role]
        expression = f"{_quoted(key)} COLLATE BINARY"
        statement = (f"SELECT {expression},count({_quoted(key)}) FROM {_quoted(table)} "
                     f"INDEXED BY {_quoted(index)} GROUP BY {expression} ORDER BY {expression}")
        query_plan = [row[3] for row in connection.execute("EXPLAIN QUERY PLAN " + statement)]
        if (not any("USING COVERING INDEX " + index in item for item in query_plan)
                or any("TEMP B-TREE" in item.upper() for item in query_plan)):
            raise UnifiedSourceError("O planejamento exige leitura sequencial pelo indice de documento.")
        cursor = connection.execute(statement)
        failure = None
        try:
            for value, count in cursor:
                if type(count) is not int or count < 1:
                    raise UnifiedSourceError("Contagem de grupo de documentos invalida.")
                normalized = join_key(value)
                totals[role] += count
                if normalized is None:
                    blanks[role] += count
                else:
                    yield normalized, count
        except BaseException as error:
            failure = error
            raise
        finally:
            _cleanup_all([cursor.close], failure)

    def plan(self, progress=None):
        """Return exact full-outer cardinality without fetching source payloads."""
        if progress is not None and not callable(progress):
            raise UnifiedSourceError("Callback de progresso invalido.")
        self.assert_unchanged()
        totals, blanks = dict.fromkeys(ROLES, 0), dict.fromkeys(ROLES, 0)
        streams = {role: self._groups(role, totals, blanks) for role in ROLES}
        expected, documents, maximum, repeated, zeros = 0, 0, 0, 0, 0
        last = monotonic()
        failure = None
        _event(progress, "planning_started", source_rows=dict(self.counts))
        try:
            with ExitStack() as handlers:
                for name, connection in self.connections.items():
                    handlers.enter_context(_sql_progress(connection, progress, "planning_counts", source=name))
                current = {role: next(streams[role], None) for role in ROLES}
                while any(value is not None for value in current.values()):
                    key = min(value[0] for value in current.values() if value is not None)
                    contribution = 1
                    for role in ROLES:
                        value = current[role]
                        if value is not None and value[0] == key:
                            contribution *= value[1]
                            current[role] = next(streams[role], None)
                    expected += contribution
                    documents += 1
                    maximum = max(maximum, contribution)
                    if key and key[0] in "0123456789" and key == key[0] * len(key):
                        repeated += 1
                        zeros += int(key[0] == "0")
                    now = monotonic()
                    if documents % 100000 == 0 or now - last >= 20:
                        self.assert_unchanged()
                        _event(progress, "planning_progress", documents=documents, expected_rows=expected,
                               source_rows_scanned=dict(totals), blank_rows=dict(blanks),
                               max_rows_per_document=maximum)
                        last = now
                if totals != self.counts:
                    raise UnifiedSourceError("As contagens reais dos indices divergem dos metadados das origens.")
                self.assert_unchanged()
        except BaseException as error:
            failure = error
            raise
        finally:
            _cleanup_all([stream.close for stream in streams.values()], failure)
        result = {
            "expected_rows": expected + sum(blanks.values()), "documents": documents,
            "source_rows": dict(totals), "blank_rows": dict(blanks),
            "max_rows_per_document": maximum,
            "repeated_digit_documents": repeated, "all_zero_documents": zeros,
        }
        _event(progress, "planning_complete", **result)
        return result

    def _close(self, original=None):
        actions = []
        for connection in self.connections.values():
            actions.extend((connection.rollback, connection.close))
        actions.extend(stream.close for stream in self._handles.values())
        self.connections = {}
        self._handles = {}
        self._active = False
        _cleanup_all(actions, original)

    def __exit__(self, exc_type, exc_value, traceback):
        self._close(exc_value)
        return False
