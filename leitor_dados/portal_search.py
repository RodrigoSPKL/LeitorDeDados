"""Private, resumable person search index for a verified unified database.

The wide source is read once. Original lineage IDs remove Cartesian repetition;
one FTS document per person makes browsing independent of the wide row count.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import hmac
from itertools import groupby
import json
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import time
import unicodedata

from .contacts_import import (ContactImportError, _cleanup, _event, _json, _publish,
                             _real_path, _regular, _signature, _sync_directory,
                             _sync_file, _transaction, _workspace_lock)
from .unified import APPLICATION_ID as SOURCE_APPLICATION_ID
from .unified_schema import LINEAGE, OUTPUT_COLUMNS, TARGET_MAPS


APPLICATION_ID = 0x4C445053
FILTERS = frozenset(("q", "documento", "nome", "telefone", "cep", "uf", "cidade", "bairro", "endereco"))
FTS_COLUMNS = ("geral", "documento", "nome", "telefone", "cep", "uf", "cidade", "bairro", "endereco")
ABBREVIATIONS = {"r": "rua", "av": "avenida", "aven": "avenida", "qd": "quadra",
                 "qdr": "quadra", "q": "quadra", "cj": "conjunto", "conj": "conjunto",
                 "st": "setor", "set": "setor", "lt": "lote", "bl": "bloco",
                 "apt": "apartamento", "apto": "apartamento", "ap": "apartamento"}
MAX_PERSON_TEXT_BYTES = 16 * 1024 * 1024
MAX_BATCH_BYTES = 64 * 1024 * 1024
MAX_RESULT_BYTES = 32 * 1024 * 1024


class PortalError(ValueError):
    pass


class PortalUnavailable(PortalError):
    pass


class PortalTimeout(PortalError):
    pass


class PortalCursorError(PortalError):
    pass


def _digits(value):
    return "".join(c for c in value if "0" <= c <= "9")


def _tokens(value, *, address=False):
    plain = "".join(c for c in unicodedata.normalize("NFKD", value.casefold())
                    if not unicodedata.combining(c))
    plain = re.sub(r"(?<=[^\W\d_])(?=\d)|(?<=\d)(?=[^\W\d_])", " ", plain)
    tokens = re.findall(r"[^\W_]+", plain, flags=re.UNICODE)
    return [ABBREVIATIONS.get(token, token) if address else token for token in tokens]


def _text(value, *, address=False):
    return " ".join(_tokens(value, address=address))


def _meta(connection):
    return dict(connection.execute("SELECT chave,valor FROM _portal_meta"))


def _set(connection, key, value):
    connection.execute("INSERT INTO _portal_meta VALUES(?,?) ON CONFLICT(chave) DO UPDATE SET valor=excluded.valor",
                       (key, str(value)))


def _same_ready_origin(expected, actual):
    """Allow a completed index after a remount or a metadata-preserving copy.

    Device/inode numbers identify live files, not their portable identity. Size,
    mtime and the validated source schema/request/counters must still match.
    This relaxation is deliberately not used for unfinished build checkpoints.
    """
    if not isinstance(expected, dict) or not isinstance(actual, dict):
        return False
    old, new = expected.get("signature"), actual.get("signature")
    if not isinstance(old, list) or not isinstance(new, list) or len(old) != 4 or len(new) != 4:
        return False
    return (old[2:] == new[2:]
            and {key: value for key, value in expected.items() if key != "signature"}
            == {key: value for key, value in actual.items() if key != "signature"})


def _identify(path, application_id):
    try:
        _regular(path)
    except ContactImportError as error:
        raise PortalUnavailable(str(error)) from None
    with path.open("rb") as stream:
        header = stream.read(100)
    if header[:16] != b"SQLite format 3\0" or int.from_bytes(header[68:72], "big") != application_id:
        raise PortalUnavailable("Arquivo de banco desconhecido; nenhum arquivo foi substituido.")


def _no_pending(path):
    for suffix in ("-journal", "-wal", "-shm"):
        extra = Path(str(path) + suffix)
        if extra.exists() or extra.is_symlink():
            raise PortalUnavailable("O banco possui trabalho pendente; preserve seus arquivos e finalize a preparacao.")


def _readonly(path):
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, isolation_level=None)
    connection.execute("PRAGMA query_only=ON")
    connection.execute("PRAGMA trusted_schema=OFF")
    connection.execute("PRAGMA cache_size=-16384")
    return connection


def _path(value):
    try:
        return _real_path(value)
    except ContactImportError as error:
        raise PortalError(str(error)) from None


@contextmanager
def _source(path):
    path = _path(path)
    _identify(path, SOURCE_APPLICATION_ID)
    _no_pending(path)
    if path.name.endswith(".parcial"):
        raise PortalUnavailable("Use o banco final publicado, nao o arquivo parcial.")
    before = _signature(path)
    connection = _readonly(path)
    failure = None
    try:
        connection.execute("BEGIN")
        meta = dict(connection.execute("SELECT chave,valor FROM _contatos_meta"))
        if meta.get("formato") != "1" or meta.get("kind") != "final" or meta.get("estado") != "verified":
            raise PortalUnavailable("A base unificada ainda nao possui verificacao final.")
        expected = int(meta.get("rows", "-1"))
        maximum = connection.execute("SELECT coalesce(max(id),0) FROM registros").fetchone()[0]
        columns = tuple(row[1] for row in connection.execute("PRAGMA table_info(registros)"))
        if expected < 0 or maximum != expected or columns != ("id", "hash", *OUTPUT_COLUMNS):
            raise PortalUnavailable("Estrutura ou contadores da base unificada divergentes.")
        identity = {"signature": before, "request": hashlib.sha256(meta.get("request", "").encode()).hexdigest(),
                    "rows": expected, "format": 1}
        if _signature(path) != before:
            raise PortalUnavailable("A base unificada mudou durante a abertura.")
        yield connection, identity
        if _signature(path) != before:
            raise PortalUnavailable("A base unificada mudou durante a preparacao.")
    except BaseException as error:
        failure = error
        raise
    finally:
        _cleanup(connection.close, failure)


def _open_build(path, identity, cache_mib):
    create = not path.exists()
    if not create:
        _identify(path, APPLICATION_ID)
    for suffix in ("-wal", "-shm"):
        if Path(str(path) + suffix).exists():
            raise PortalUnavailable("O indice possui WAL/SHM pendente; preserve o trabalho.")
    connection = sqlite3.connect(path.as_uri() + "?mode=rwc", uri=True, isolation_level=None)
    try:
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA temp_store=FILE")
        connection.execute(f"PRAGMA cache_size=-{cache_mib * 1024}")
        if create:
            with _transaction(connection):
                connection.execute(f"PRAGMA application_id={APPLICATION_ID}")
                connection.execute("CREATE TABLE _portal_meta(chave TEXT PRIMARY KEY,valor TEXT NOT NULL)")
                for key, value in (("format", "1"), ("source", _json(identity)), ("state", "building"),
                                   ("last_source_id", 0), ("last_person_id", 0),
                                   ("cursor_secret", secrets.token_hex(32)), ("generation", secrets.token_hex(16))):
                    _set(connection, key, value)
                connection.execute("CREATE TABLE people(id INTEGER PRIMARY KEY,document_key TEXT NOT NULL UNIQUE,"
                                   "documento TEXT NOT NULL,document_digits TEXT NOT NULL,nome TEXT,"
                                   "telefones INTEGER NOT NULL DEFAULT 0,enderecos INTEGER NOT NULL DEFAULT 0,"
                                   "auxilios INTEGER NOT NULL DEFAULT 0)")
                connection.execute("CREATE TABLE facts(id INTEGER PRIMARY KEY,person_id INTEGER NOT NULL,kind TEXT NOT NULL,"
                                   "source_id INTEGER NOT NULL,payload TEXT NOT NULL,UNIQUE(kind,source_id))")
                names = ",".join(FTS_COLUMNS)
                connection.execute(f"CREATE VIRTUAL TABLE person_fts USING fts5({names},content='',"
                                   "tokenize='unicode61 remove_diacritics 2',prefix='2 3 4')")
        elif _meta(connection).get("source") != _json(identity) or _meta(connection).get("format") != "1":
            raise PortalUnavailable("A origem mudou ou o indice pertence a outra preparacao; preserve o parcial.")
        connection.execute("CREATE TEMP TABLE incoming(kind TEXT,source_id INTEGER,document_key TEXT,documento TEXT,"
                           "document_digits TEXT,payload TEXT)")
        return connection
    except BaseException as error:
        _cleanup(connection.close, error)
        raise


def _incoming(rows):
    seen = {}
    positions = {name: index for index, name in enumerate(OUTPUT_COLUMNS)}
    for row in rows:
        values = row[1:]
        document = values[positions["documento"]]
        if not isinstance(document, str):
            raise PortalError("Documento da base deve ser texto.")
        for role, lineage in LINEAGE.items():
            source_id = values[positions[lineage]]
            if source_id is None:
                continue
            if type(source_id) is not int or source_id <= 0:
                raise PortalError("Identificador de origem invalido.")
            identifier = (role, source_id)
            if identifier in seen:
                continue
            payload = {original: values[positions[target]] for original, target in TARGET_MAPS[role].items()}
            payload["id"] = source_id
            payload["documento"] = document
            document_key = "d:" + document if document.strip() else f"b:{role}:{source_id}"
            seen[identifier] = (role, source_id, document_key, document, _digits(document), _json(payload))
    return list(seen.values())


def _copy_batch(connection, rows, last):
    incoming = _incoming(rows)
    with _transaction(connection):
        connection.execute("DELETE FROM incoming")
        connection.executemany("INSERT INTO incoming VALUES(?,?,?,?,?,?)", incoming)
        connection.execute("INSERT OR IGNORE INTO people(document_key,documento,document_digits) "
                           "SELECT document_key,documento,document_digits FROM incoming")
        connection.execute("INSERT OR IGNORE INTO facts(person_id,kind,source_id,payload) "
                           "SELECT p.id,i.kind,i.source_id,i.payload FROM incoming i JOIN people p ON p.document_key=i.document_key")
        _set(connection, "last_source_id", last)


def _source_batch(source, columns, last, batch_size):
    rows, size = [], 0
    cursor = source.execute(f"SELECT id,{columns} FROM registros WHERE id>? ORDER BY id LIMIT ?", (last, batch_size))
    try:
        for row in cursor:
            row_size = sum(len(value.encode("utf-8")) if isinstance(value, str) else 16 for value in row)
            if row_size > MAX_BATCH_BYTES:
                raise PortalError("Um registro excede o limite de memoria da indexacao.")
            if rows and size + row_size > MAX_BATCH_BYTES:
                break
            rows.append(row)
            size += row_size
    finally:
        cursor.close()
    return rows


def _person_text(document, facts):
    fields = {name: [] for name in FTS_COLUMNS}
    fields["documento"].extend((document, _digits(document)))
    fields["geral"].extend((document, _digits(document)))
    counts = {"telefones": 0, "enderecos": 0, "auxilios": 0}
    names = []
    total = 0
    for kind, payload in facts:
        data = json.loads(payload)
        counts["auxilios" if kind == "auxilio" else kind] += 1
        if kind == "auxilio":
            name = data.get("nome") or ""
            if name:
                names.append(name)
                fields["nome"].append(_text(name))
            # Keep original JSON and provenance in facts; indexing them would
            # repeatedly add the same text and private filenames to token lists.
            values = [value for key, value in data.items() if key not in
                      {"dados_original", "arquivo_origem", "tabela_origem", "documento"} and isinstance(value, str)]
            fields["geral"].extend(_text(value) for value in values)
        elif kind == "telefones":
            local = _digits(data.get("telefone") or "")
            full = _digits(data.get("ddd") or "") + local
            for value in (local, full, "55" + full if full else ""):
                if value:
                    fields["telefone"].append(value)
                    fields["geral"].append(value)
            fields["geral"].append(_text(data.get("ddd") or ""))
        else:
            for name in ("cep", "uf", "cidade", "bairro", "endereco"):
                value = data.get(name) or ""
                normalized = _digits(value) if name == "cep" else _text(value, address=name in {"bairro", "endereco"})
                fields[name].append(normalized)
                fields["geral"].append(normalized)
        total += len(payload.encode("utf-8"))
        if total > MAX_PERSON_TEXT_BYTES:
            raise PortalError("Uma pessoa excede o limite de 16 MiB de informacoes; fontes preservadas.")
    return [" ".join(dict.fromkeys(fields[name])) for name in FTS_COLUMNS], (names[0] if names else None), counts


def build_portal_index(database, output, *, cache_mib=1024, batch_size=10000, progress=None):
    """Build without modifying the source; repeat with the same paths to resume."""
    if type(cache_mib) is not int or not 16 <= cache_mib <= 16384:
        raise PortalError("cache-mib deve estar entre 16 e 16384.")
    if type(batch_size) is not int or not 1 <= batch_size <= 100000:
        raise PortalError("batch-size deve estar entre 1 e 100000.")
    database, output = _path(database), _path(output)
    partial, workspace = output.with_name(output.name + ".parcial"), output.with_name(output.name + ".work")
    temp_dir = workspace / "tmp"
    for path in (partial, workspace, temp_dir):
        _path(path)
    reserved = {database, *(Path(str(database) + suffix) for suffix in ("-journal", "-wal", "-shm"))}
    if reserved.intersection((output, partial, workspace, temp_dir)) or database.is_relative_to(workspace):
        raise PortalError("O indice nao pode substituir ou conter a base de origem.")
    with _source(database) as (source, identity):
        if output.exists():
            _identify(output, APPLICATION_ID)
            _no_pending(output)
            with _closing_readonly(output) as completed:
                meta = _meta(completed)
                if (meta.get("state") != "ready"
                        or not _same_ready_origin(json.loads(meta.get("source", "null")), identity)):
                    raise PortalUnavailable("O indice existente nao corresponde a esta base final.")
                result = {"database": str(output), "indexed_documents": int(meta["documents"]),
                          "indexed_records": int(meta["facts"]), "source_rows": identity["rows"]}
                _event(progress, "complete", already_complete=True, **result)
                return result
        ancestor = output.parent
        while not ancestor.exists():
            ancestor = ancestor.parent
        free = shutil.disk_usage(ancestor).free
        _event(progress, "portal_disk_space", free_bytes=free, minimum_free_bytes=16 * 1024**2)
        if free < 16 * 1024**2:
            raise PortalError("Espaco livre insuficiente para iniciar ou retomar o indice.")
        with _workspace_lock(output, workspace, temp_dir):
            connection = _open_build(partial, identity, cache_mib)
            failure = None
            try:
                last = int(_meta(connection)["last_source_id"])
                if not 0 <= last <= identity["rows"]:
                    raise PortalError("Checkpoint invalido; preserve o indice parcial.")
                columns = ",".join('"' + name + '"' for name in OUTPUT_COLUMNS)
                while last < identity["rows"]:
                    if _signature(database) != identity["signature"]:
                        raise PortalUnavailable("A origem mudou; preparacao interrompida.")
                    rows = _source_batch(source, columns, last, batch_size)
                    if not rows:
                        raise PortalError("A base terminou antes do contador confirmado.")
                    last = rows[-1][0]
                    _copy_batch(connection, rows, last)
                    _event(progress, "portal_source_committed", rows=last, source_rows=identity["rows"])
                if _meta(connection).get("facts_index") != "complete":
                    _event(progress, "portal_building_fact_index")
                    with _transaction(connection):
                        connection.execute("CREATE INDEX idx_portal_facts_person ON facts(person_id,kind,id)")
                        connection.execute("CREATE INDEX idx_portal_document_digits ON people(document_digits)")
                        connection.execute("CREATE INDEX idx_portal_documento ON people(documento)")
                        _set(connection, "facts_index", "complete")
                last_person = int(_meta(connection)["last_person_id"])
                while True:
                    people = connection.execute("SELECT id,documento FROM people WHERE id>? ORDER BY id LIMIT ?",
                                                (last_person, min(batch_size, 1000))).fetchall()
                    if not people:
                        break
                    upper = people[-1][0]
                    documents_by_id = dict(people)
                    fts_rows, updates, size = [], [], 0
                    cursor = connection.execute(
                        "SELECT person_id,kind,payload FROM facts WHERE person_id>? AND person_id<=? ORDER BY person_id,kind,id",
                        (last_person, upper))
                    try:
                        for person_id, rows in groupby(cursor, lambda row: row[0]):
                            values, name, counts = _person_text(documents_by_id[person_id], ((row[1], row[2]) for row in rows))
                            fts_rows.append((person_id, *values))
                            updates.append((name, counts["telefones"], counts["enderecos"], counts["auxilios"], person_id))
                            size += sum(len(value.encode("utf-8")) for value in values)
                            upper = person_id
                            if size >= MAX_BATCH_BYTES:
                                break
                    finally:
                        cursor.close()
                    with _transaction(connection):
                        connection.executemany("INSERT INTO person_fts(rowid," + ",".join(FTS_COLUMNS) + ") VALUES(" +
                                               ",".join("?" for _ in range(len(FTS_COLUMNS) + 1)) + ")", fts_rows)
                        connection.executemany("UPDATE people SET nome=?,telefones=?,enderecos=?,auxilios=? WHERE id=?", updates)
                        _set(connection, "last_person_id", upper)
                    last_person = upper
                    _event(progress, "portal_people_committed", indexed_documents=last_person)
                    if _signature(database) != identity["signature"]:
                        raise PortalUnavailable("A origem mudou; preparacao interrompida.")
                _event(progress, "portal_verifying_index")
                documents = connection.execute("SELECT count(*) FROM people").fetchone()[0]
                fact_count = connection.execute("SELECT count(*) FROM facts").fetchone()[0]
                indexed = connection.execute("SELECT count(*) FROM person_fts").fetchone()[0]
                if documents != indexed or connection.execute(
                        "SELECT coalesce(sum(telefones+enderecos+auxilios),0) FROM people").fetchone()[0] != fact_count:
                    raise PortalError("Contadores do indice de pesquisa divergentes.")
                connection.execute("INSERT INTO person_fts(person_fts) VALUES('integrity-check')")
                with _transaction(connection):
                    for key, value in (("state", "ready"), ("documents", documents), ("facts", fact_count)):
                        _set(connection, key, value)
                if _signature(database) != identity["signature"]:
                    raise PortalUnavailable("A origem mudou; indice nao publicado.")
                connection.close()
                connection = None
                _sync_file(partial)
                _sync_directory(output.parent)
                _publish(partial, output)
                _sync_directory(output.parent)
                result = {"database": str(output), "indexed_documents": documents,
                          "indexed_records": fact_count, "source_rows": identity["rows"]}
                _event(progress, "complete", **result)
                return result
            except BaseException as error:
                failure = error
                raise
            finally:
                if connection is not None:
                    _cleanup(connection.close, failure)


@contextmanager
def _closing_readonly(path):
    connection = _readonly(path)
    failure = None
    try:
        yield connection
    except BaseException as error:
        failure = error
        raise
    finally:
        _cleanup(connection.close, failure)


def validate_filters(filters):
    if not isinstance(filters, dict) or set(filters) - FILTERS:
        raise PortalError("Filtros desconhecidos.")
    clean = {}
    for name, value in filters.items():
        if not isinstance(value, str) or len(value) > 256:
            raise PortalError("Cada filtro deve ter no maximo 256 caracteres.")
        value = value.strip()
        if not value:
            continue
        if any(ord(character) < 32 for character in value):
            raise PortalError("O filtro contem caracteres de controle.")
        if name in {"documento", "telefone", "cep"}:
            value = _digits(value)
            if len(value) < 3:
                raise PortalError("Documento, telefone e CEP precisam de pelo menos tres digitos.")
        elif name == "uf":
            if not re.fullmatch(r"[A-Za-z]{2}", value):
                raise PortalError("Informe a UF com duas letras.")
            value = value.upper()
        else:
            tokens = _tokens(value, address=name in {"q", "bairro", "endereco"})
            if name == "q" and re.fullmatch(r"[\d\s().+/-]+", value):
                tokens = [_digits(value)]
                if len(tokens[0]) < 3:
                    raise PortalError("Uma pesquisa numerica precisa de pelo menos tres digitos.")
            allow_small_number = name in {"q", "bairro", "endereco"} and len(tokens) > 1
            if not tokens or len(tokens) > 12 or any(len(token) < 2 and not (allow_small_number and token.isdigit()) for token in tokens):
                raise PortalError("Use ate doze termos com pelo menos dois caracteres cada.")
            value = " ".join(tokens)
        clean[name] = value
    if not clean:
        raise PortalError("Informe pelo menos um criterio de pesquisa.")
    return clean


def _match(filters):
    clauses = []
    for name, value in sorted(filters.items()):
        column = "geral" if name == "q" else name
        for token in value.split():
            # Tokens are normalized alphanumeric strings, not caller supplied
            # MATCH syntax. Double quoting remains defensive for Unicode.
            quoted = '"' + token.replace('"', '""') + '"'
            exact = (name == "uf" or token.isdigit() and len(token) == 1
                     or name == "documento" and len(token) in {11, 14}
                     or name == "cep" and len(token) == 8)
            clauses.append(column + ":" + quoted + ("" if exact else "*"))
    return " AND ".join(clauses)


def _unbase64(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


class PortalSearch:
    def __init__(self, index_path, source_path, *, timeout_seconds=8):
        self.index_path = Path(index_path).absolute()
        self.source_path = Path(source_path).absolute()
        if not isinstance(timeout_seconds, (int, float)) or not 0.01 <= timeout_seconds <= 300:
            raise PortalError("Tempo limite de pesquisa invalido.")
        self.timeout_seconds = timeout_seconds
        self._approved_source = None

    def status(self):
        result = {"state": "missing", "indexed_documents": 0, "indexed_records": 0, "auth_required": True}
        try:
            if not self.index_path.exists():
                if self.index_path.with_name(self.index_path.name + ".parcial").exists():
                    result["state"] = "indexing"
                return result
            with self._connect() as (connection, meta):
                result.update(state="ready", indexed_documents=int(meta["documents"]), indexed_records=int(meta["facts"]))
        except PortalUnavailable:
            result["state"] = "stale"
        except (sqlite3.Error, OSError, ValueError, KeyError):
            result["state"] = "invalid"
        return result

    @contextmanager
    def _connect(self):
        try:
            _identify(self.index_path, APPLICATION_ID)
            _no_pending(self.index_path)
            index_signature = _signature(self.index_path)
            _identify(self.source_path, SOURCE_APPLICATION_ID)
            _no_pending(self.source_path)
            signature = _signature(self.source_path)
            with _closing_readonly(self.index_path) as connection:
                connection.execute("BEGIN")
                meta = _meta(connection)
                if meta.get("format") != "1" or meta.get("state") != "ready":
                    raise PortalUnavailable("O indice de pesquisa ainda nao esta pronto.")
                expected_source = json.loads(meta["source"])
                if expected_source.get("signature") != signature:
                    approved = (tuple(signature), meta["source"])
                    if self._approved_source != approved:
                        if expected_source.get("signature", [])[2:] != signature[2:]:
                            raise PortalUnavailable("A base mudou desde a indexacao; prepare um novo indice.")
                        # Metadata is read only when dev/inode changes. Once
                        # approved, subsequent requests use the live stat guard.
                        with _source(self.source_path) as (_, actual_source):
                            if actual_source["signature"] != signature or not _same_ready_origin(expected_source, actual_source):
                                raise PortalUnavailable("A base nao corresponde ao indice de pesquisa.")
                        self._approved_source = approved
                deadline = time.monotonic() + self.timeout_seconds
                connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
                yield connection, meta
                if _signature(self.source_path) != signature:
                    raise PortalUnavailable("A base mudou durante a pesquisa.")
                if _signature(self.index_path) != index_signature:
                    raise PortalUnavailable("O indice mudou durante a pesquisa.")
        except sqlite3.OperationalError as error:
            if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
                raise PortalTimeout("A pesquisa excedeu o tempo limite; refine os filtros.") from None
            raise PortalUnavailable("O indice de pesquisa nao pode ser consultado.") from None
        except (OSError, KeyError, json.JSONDecodeError) as error:
            raise PortalUnavailable("A base ou o indice de pesquisa nao esta disponivel.") from None

    @staticmethod
    def _query_hash(filters):
        return hashlib.sha256(_json(filters).encode()).hexdigest()

    def _decode_cursor(self, cursor, filters, meta):
        if cursor is None:
            return 0
        try:
            if not isinstance(cursor, str) or len(cursor) > 1000:
                raise ValueError
            encoded, signature = cursor.split(".")
            payload = _unbase64(encoded)
            expected = hmac.new(bytes.fromhex(meta["cursor_secret"]), payload, hashlib.sha256).digest()
            if not hmac.compare_digest(expected, _unbase64(signature)):
                raise ValueError
            data = json.loads(payload)
            if (data.get("g") != meta["generation"] or data.get("q") != self._query_hash(filters)
                    or type(data.get("last")) is not int or data["last"] < 0
                    or type(data.get("until")) is not int or data["until"] < time.time()):
                raise ValueError
            return data["last"]
        except (ValueError, KeyError, TypeError):
            raise PortalCursorError("Pagina expirada ou invalida; repita a pesquisa.") from None

    def _cursor(self, last, filters, meta):
        payload = _json({"g": meta["generation"], "q": self._query_hash(filters), "last": last,
                         "until": int(time.time()) + 3600}).encode()
        signature = hmac.new(bytes.fromhex(meta["cursor_secret"]), payload, hashlib.sha256).digest()
        return ".".join(base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii") for value in (payload, signature))

    def _people(self, connection, ids, *, details=3):
        people, result_bytes = [], 0
        for person_id in ids:
            row = connection.execute("SELECT documento,nome,telefones,enderecos,auxilios FROM people WHERE id=?", (person_id,)).fetchone()
            if row is None:
                raise PortalUnavailable("Pessoa ausente no indice de pesquisa.")
            person = {"id": person_id, "documento": row[0], "nome": row[1],
                      "counts": dict(zip(("telefones", "enderecos", "auxilios"), row[2:]))}
            for role, key in (("telefones", "telefones"), ("enderecos", "enderecos"), ("auxilio", "auxilios")):
                person[key] = []
                for (payload,) in connection.execute(
                        "SELECT payload FROM facts WHERE person_id=? AND kind=? ORDER BY id LIMIT ?", (person_id, role, details)):
                    result_bytes += len(payload.encode("utf-8"))
                    if result_bytes > MAX_RESULT_BYTES:
                        raise PortalError("O resultado excede o limite de memoria; refine os filtros ou reduza a quantidade.")
                    person[key].append(json.loads(payload))
            person["truncated"] = any(count > details for count in person["counts"].values())
            people.append(person)
        return people

    def search(self, filters, *, limit=25, cursor=None):
        filters = validate_filters(filters)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise PortalError("A pagina deve ter entre 1 e 100 pessoas.")
        with self._connect() as (connection, meta):
            last = self._decode_cursor(cursor, filters, meta)
            ids = [row[0] for row in connection.execute(
                "SELECT rowid FROM person_fts WHERE person_fts MATCH ? AND rowid>? ORDER BY rowid LIMIT ?",
                (_match(filters), last, limit + 1))]
            has_more = len(ids) > limit
            ids = ids[:limit]
            return {"people": self._people(connection, ids), "has_more": has_more, "limit": limit,
                    "next_cursor": self._cursor(ids[-1], filters, meta) if has_more else None}

    def person(self, documento):
        if not isinstance(documento, str) or not documento.strip() or len(documento) > 256:
            raise PortalError("Informe um documento preenchido.")
        with self._connect() as (connection, meta):
            ids = [row[0] for row in connection.execute("SELECT id FROM people WHERE documento=? ORDER BY id LIMIT 2", (documento,))]
            if len(ids) != 1:
                raise PortalError("Documento nao encontrado ou ambiguo.")
            return self._people(connection, ids, details=100)[0]

    def export_people(self, filters, limit=1000):
        filters = validate_filters(filters)
        if type(limit) is not int or not 1 <= limit <= 10000:
            raise PortalError("A exportacao deve ter entre 1 e 10000 pessoas.")
        with self._connect() as (connection, meta):
            ids = [row[0] for row in connection.execute(
                "SELECT rowid FROM person_fts WHERE person_fts MATCH ? ORDER BY rowid LIMIT ?", (_match(filters), limit))]
            return self._people(connection, ids, details=100)
