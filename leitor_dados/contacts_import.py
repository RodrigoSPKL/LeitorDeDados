"""Build indexed contact tables without changing the original pipe-delimited files.

Loading is append-only and resumable. Deduplication and index creation happen only
after loading, using SQLite's disk sorter rather than a random-write hash index.
Run offline in a dedicated process: SQLite's temporary directory and the umask
are process-global settings, restored when this operation exits.
"""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
import codecs
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
from time import monotonic

from .contacts_reader import ContactReadError, ContactReader
from .sqlite_errors import sqlite_error_details
from .uf_subset import _lock


APPLICATION_ID = 0x4C444354
HEADERS = {
    "telefones": ("tipo_pessoa", "documento", "ddd", "telefone", "fone_nota", "classificacao",
                  "dtatualizacao", "bloqueio", "blacklist", "cpfvalido", "whatsapp"),
    "enderecos": ("tipo_pessoa", "documento", "cep", "uf", "cidade", "bairro", "endereco",
                  "latitude", "longitude", "dtatualizacao"),
}
FILENAMES = {"telefones": "TELS-Export.csv", "enderecos": "ENDS-Export.csv"}
INDEXES = (
    ("telefones", "idx_telefones_hash", ("hash",), True),
    ("telefones", "idx_telefones_documento", ("documento",), False),
    ("telefones", "idx_telefones_ddd_telefone", ("ddd", "telefone"), False),
    ("telefones", "idx_telefones_telefone", ("telefone",), False),
    ("enderecos", "idx_enderecos_hash", ("hash",), True),
    ("enderecos", "idx_enderecos_documento", ("documento",), False),
    ("enderecos", "idx_enderecos_cep", ("cep",), False),
    ("enderecos", "idx_enderecos_uf_cidade", ("uf", "cidade"), False),
)
BATCH_BYTES = 64 * 1024**2
MAX_ROW_BYTES = 4 * 1024**2


class ContactImportError(ValueError):
    pass


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _quoted(value):
    return '"' + value.replace('"', '""') + '"'


def _record_hash(columns, values):
    return hashlib.sha256(_json(dict(zip(columns, values))).encode("utf-8")).digest()


def _event(progress, stage, **values):
    if progress is not None:
        progress({"stage": stage, **values})


def _cleanup(action, original=None):
    """Cleanup failures must not replace an exception already in flight."""
    try:
        action()
    except BaseException as error:
        if original is None:
            raise
        if isinstance(error, sqlite3.Error):
            try:
                original.add_note("Falha adicional de limpeza SQLite: " + _json(sqlite_error_details(error)))
            except BaseException:
                pass  # Even diagnostic formatting must preserve the first error.


def _cleanup_all(actions, original=None):
    first = original
    for action in actions:
        try:
            _cleanup(action, first)
        except BaseException as error:
            first = error
    if original is None and first is not None:
        raise first


def _signature(path):
    value = path.stat()
    return [value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns]


def _regular(path):
    value = path.lstat()
    if path.is_symlink() or not stat.S_ISREG(value.st_mode) or value.st_nlink != 1:
        raise ContactImportError("O arquivo deve ser regular e nao pode ser um link.")


def _real_path(path):
    original = Path(path).absolute()
    if original != original.resolve():
        raise ContactImportError("Use caminhos reais, sem links ou componentes '..'.")
    return original


def _assert_sources(sources):
    for source in sources.values():
        path = Path(source["path"])
        _regular(path)
        if _signature(path) != source["signature"]:
            raise ContactImportError("Uma fonte mudou desde o inicio da importacao; escolha outro destino.")


def _metadata(connection):
    return dict(connection.execute("SELECT chave,valor FROM _contatos_meta"))


def _set_meta(connection, key, value):
    connection.execute("INSERT INTO _contatos_meta(chave,valor) VALUES (?,?) "
                       "ON CONFLICT(chave) DO UPDATE SET valor=excluded.valor", (key, str(value)))


def _canonical_encoding(value):
    if not isinstance(value, str) or not value:
        raise ContactImportError("Codificacao por fonte invalida.")
    try:
        selected = codecs.lookup(value).name
        "".encode(selected)
        return selected
    except (LookupError, TypeError):
        raise ContactImportError("Codificacao por fonte desconhecida ou nao textual.") from None


def _source_encodings(options):
    if options is None:
        return {}
    if not isinstance(options, Mapping) or set(options) - set(HEADERS):
        raise ContactImportError("Mapeamento de codificacoes por fonte invalido.")
    return {table: _canonical_encoding(value) for table, value in options.items()}


def _prepare_source_encodings(connection, overrides, partial_exists):
    """Validate every decoder decision before loading or changing any source."""
    meta = _metadata(connection)
    saved = {table: (encoding, rows, complete) for table, encoding, rows, complete in connection.execute(
        "SELECT tabela,encoding,linhas,completo FROM _contatos_fontes")}
    effective, updates, resets = {}, {}, []
    for table in HEADERS:
        saved_encoding, rows, complete = saved[table]
        previous = _canonical_encoding(saved_encoding) if saved_encoding is not None else None
        key = "encoding_override:" + table
        policy = _canonical_encoding(meta[key]) if key in meta else None
        desired = overrides.get(table, policy)
        if desired is None:
            continue
        effective[table] = desired
        if previous != desired:
            # Metadata alone is insufficient: an old/inconsistent checkpoint
            # must not allow reinterpretation of already materialized rows.
            if (rows != 0 or complete or partial_exists
                    or connection.execute(f"SELECT 1 FROM {_quoted(table)} LIMIT 1").fetchone() is not None):
                raise ContactImportError("Nao e permitido mudar a codificacao de uma fonte ja carregada ou com banco parcial.")
            resets.append(table)
        if policy != desired:
            updates[key] = desired
    if updates or resets:
        with _transaction(connection):
            for key, value in updates.items():
                _set_meta(connection, key, value)
            for table in resets:
                # TextIO cookies include decoder state. Even a header-only
                # checkpoint cannot be reused under a different decoder.
                connection.execute("UPDATE _contatos_fontes SET encoding=NULL,cookie=NULL WHERE tabela=?", (table,))
    return effective


def _encoding_metadata(connection):
    result = {key: value for key, value in _metadata(connection).items()
              if key.startswith("encoding_override:")}
    for table, encoding in connection.execute("SELECT tabela,encoding FROM _contatos_fontes"):
        if encoding is not None:
            result["encoding_selected:" + table] = _canonical_encoding(encoding)
    return result


def _save_encoding_metadata(connection, values):
    meta = _metadata(connection)
    changed = {key: value for key, value in values.items() if meta.get(key) != value}
    if changed:
        with _transaction(connection):
            for key, value in changed.items():
                _set_meta(connection, key, value)


def _validate_completed_encodings(connection, overrides):
    meta = _metadata(connection)
    for table, desired in overrides.items():
        selected = meta.get("encoding_selected:" + table)
        policy = meta.get("encoding_override:" + table)
        known = _canonical_encoding(selected or policy) if selected or policy else None
        if known != desired or (policy is not None and _canonical_encoding(policy) != desired):
            raise ContactImportError("O banco publicado usa outra codificacao por fonte; nada foi alterado.")


@contextmanager
def _transaction(connection):
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
        connection.commit()
    except BaseException as error:
        _cleanup(connection.rollback, error)
        raise


@contextmanager
def _sql_progress(connection, progress, stage, **values):
    started = last = monotonic()
    callback_error = []
    _event(progress, stage, **values)

    def heartbeat():
        nonlocal last
        now = monotonic()
        if now - last >= 20:
            last = now
            try:
                _event(progress, stage, heartbeat=True, elapsed_seconds=round(now - started), **values)
            except BaseException as error:
                callback_error.append(error)
                return 1
        return 0

    connection.set_progress_handler(heartbeat, 10000)
    failure = None
    try:
        yield
    except sqlite3.Error as error:
        failure = error
        try:
            context = {key: values[key] for key in ("table", "index", "source_rows") if key in values}
            _event(progress, "sqlite_error", operation=stage, **context, **sqlite_error_details(error))
        except BaseException:
            pass
        if callback_error:
            failure = callback_error[0]
            raise failure
        raise
    except BaseException as error:
        failure = error
        raise
    finally:
        _cleanup(lambda: connection.set_progress_handler(None, 0), failure)


def _identify(path):
    _regular(path)
    with path.open("rb") as stream:
        header = stream.read(100)
    if header[:16] != b"SQLite format 3\0" or int.from_bytes(header[68:72], "big") != APPLICATION_ID:
        raise ContactImportError("Um banco existente nao pertence a este importador; nada foi sobrescrito.")


@contextmanager
def _temporary_directory(path):
    connection = sqlite3.connect(":memory:")
    previous = ""
    changed = False
    failure = None
    try:
        selected = connection.execute("PRAGMA temp_store_directory").fetchone()
        previous = selected[0] if selected else ""
        directory = str(path).replace("'", "''")
        connection.execute(f"PRAGMA temp_store_directory='{directory}'")
        changed = True
        selected = connection.execute("PRAGMA temp_store_directory").fetchone()
        if not selected or Path(selected[0]).resolve() != path:
            raise ContactImportError("SQLite nao confirmou a pasta temporaria no disco de destino.")
        yield
    except BaseException as error:
        failure = error
        raise
    finally:
        actions = []
        if changed:
            directory = previous.replace("'", "''")
            actions.append(lambda: connection.execute(f"PRAGMA temp_store_directory='{directory}'"))
        actions.append(connection.close)
        _cleanup_all(actions, failure)


@contextmanager
def _workspace_lock(output, workspace, temp_dir):
    previous_umask = os.umask(0o077)
    try:
        output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        workspace.mkdir(exist_ok=True, mode=0o700)
        temp_dir.mkdir(exist_ok=True, mode=0o700)
        if workspace.stat().st_dev != output.parent.stat().st_dev or temp_dir.stat().st_dev != workspace.stat().st_dev:
            raise ContactImportError("A preparacao e os temporarios devem ficar no mesmo disco do destino.")
        with _lock(workspace / "import.lock"), _temporary_directory(temp_dir):
            yield
    finally:
        os.umask(previous_umask)


def _open_completed(path, request):
    _identify(path)
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA trusted_schema=OFF")
        meta = _metadata(connection)
        if (meta.get("formato") != "1" or meta.get("kind") != "final"
                or meta.get("request") != request or meta.get("estado") != "verified"):
            raise ContactImportError("O banco existente pertence a outra origem/configuracao ou nao esta verificado.")
        return connection
    except BaseException as error:
        _cleanup(connection.close, error)
        raise


def _open_database(path, kind, request, temp_dir, cache_mib):
    create = not path.exists()
    if not create:
        _identify(path)
    for suffix in ("-wal", "-shm"):
        if Path(str(path) + suffix).exists() or Path(str(path) + suffix).is_symlink():
            raise ContactImportError("Ha WAL/SHM no destino. Feche outros programas; nao apague esses arquivos.")
    journal = Path(str(path) + "-journal")
    if journal.exists() or journal.is_symlink():
        _regular(journal)
        if create:
            raise ContactImportError("Ha um journal sem banco correspondente; preserve os arquivos.")
    connection = sqlite3.connect(str(path), isolation_level=None, uri=True)
    try:
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute(f"PRAGMA cache_size=-{cache_mib * 1024}")
        connection.execute("PRAGMA temp_store=FILE")
        selected = connection.execute("PRAGMA temp_store_directory").fetchone()
        if not selected or Path(selected[0]).resolve() != temp_dir:
            raise ContactImportError("SQLite nao confirmou a pasta temporaria no disco de destino.")
        if create:
            with _transaction(connection):
                connection.execute(f"PRAGMA application_id={APPLICATION_ID}")
                connection.execute("CREATE TABLE _contatos_meta(chave TEXT PRIMARY KEY,valor TEXT NOT NULL)")
                for key, value in (("formato", "1"), ("kind", kind), ("request", request), ("estado", "loading")):
                    _set_meta(connection, key, value)
                if kind == "stage":
                    connection.execute("CREATE TABLE _contatos_fontes(tabela TEXT PRIMARY KEY,encoding TEXT,"
                                       "cookie TEXT,linhas INTEGER NOT NULL DEFAULT 0,completo INTEGER NOT NULL DEFAULT 0)")
                    for table, columns in HEADERS.items():
                        fields = ",".join(f"{_quoted(column)} TEXT NOT NULL" for column in columns)
                        connection.execute(f"CREATE TABLE {_quoted(table)}(hash BLOB NOT NULL CHECK(length(hash)=32),{fields})")
                        connection.execute("INSERT INTO _contatos_fontes(tabela) VALUES (?)", (table,))
                else:
                    connection.execute("CREATE TABLE _contatos_tabelas(tabela TEXT PRIMARY KEY,"
                                       "linhas_origem INTEGER NOT NULL,linhas INTEGER NOT NULL,duplicadas INTEGER NOT NULL)")
        else:
            meta = _metadata(connection)
            if meta.get("formato") != "1" or meta.get("kind") != kind or meta.get("request") != request:
                raise ContactImportError("A origem, esquema ou configuracao difere da execucao anterior; escolha outro destino.")
        return connection
    except BaseException as error:
        _cleanup(connection.close, error)
        raise


def _load_source(connection, table, source, encoding, batch_size, progress):
    saved_encoding, cookie, committed, complete = connection.execute(
        "SELECT encoding,cookie,linhas,completo FROM _contatos_fontes WHERE tabela=?", (table,)).fetchone()
    if complete:
        _event(progress, "source_already_loaded", table=table, rows=committed)
        return
    selected_encoding = saved_encoding or encoding
    _event(progress, "detecting_encoding" if selected_encoding == "auto" else "opening_source",
           table=table, rows=committed)
    columns = HEADERS[table]
    statement = f"INSERT INTO {_quoted(table)}(hash,{','.join(map(_quoted, columns))}) VALUES ({','.join('?' for _ in range(len(columns) + 1))})"
    with ContactReader(Path(source["path"]), columns, encoding=selected_encoding, resume_cookie=cookie) as reader:
        reader.assert_unchanged()
        _assert_sources({table: source})
        # Persist the decoder and the position after the header before loading.
        with _transaction(connection):
            connection.execute("UPDATE _contatos_fontes SET encoding=?,cookie=? WHERE tabela=?",
                               (reader.encoding, str(reader.cookie), table))
        _event(progress, "encoding_selected", table=table, encoding=reader.encoding)
        batch, batch_bytes, last_cookie = [], 0, str(reader.cookie)

        def commit_batch(*, finished=False):
            nonlocal committed, batch_bytes
            reader.assert_unchanged()
            _assert_sources({table: source})
            added = len(batch)
            with _transaction(connection):
                if batch:
                    connection.executemany(statement, batch)
                connection.execute("UPDATE _contatos_fontes SET cookie=?,linhas=?,completo=? WHERE tabela=?",
                                   (str(reader.cookie) if finished else last_cookie,
                                    committed + added, int(finished), table))
            committed += added
            batch.clear()
            batch_bytes = 0
            _event(progress, "rows_loaded", table=table, rows=committed, batch_rows=added, complete=finished)

        for values, position in reader:
            if len(values) != len(columns) or any(not isinstance(value, str) for value in values):
                raise ContactImportError("Registro com quantidade ou tipo de campos invalido.")
            payload = _json(dict(zip(columns, values))).encode("utf-8")
            if len(payload) > MAX_ROW_BYTES:
                raise ContactImportError("Registro convertido excede 4 MiB.")
            size = len(payload) + 32
            if batch and batch_bytes + size > BATCH_BYTES:
                commit_batch()
            batch.append((hashlib.sha256(payload).digest(), *values))
            batch_bytes += size
            last_cookie = str(position)
            if len(batch) >= batch_size or batch_bytes >= BATCH_BYTES:
                commit_batch()
        commit_batch(finished=True)


def _build_table(connection, table, source_rows, progress):
    key = "table:" + table
    if _metadata(connection).get(key) == "complete":
        _event(progress, "table_already_built", table=table)
        return
    columns = HEADERS[table]
    fields = ",".join(f"{_quoted(column)} TEXT NOT NULL" for column in columns)
    selected = "hash," + ",".join(map(_quoted, columns))
    with _sql_progress(connection, progress, "deduplicating", table=table, source_rows=source_rows):
        with _transaction(connection):
            connection.execute(f"CREATE TABLE {_quoted(table)}(hash BLOB NOT NULL CHECK(length(hash)=32),{fields})")
            # There are deliberately no indexes on the append-only raw table.
            # GROUP BY/ORDER BY the same complete key uses the external sorter;
            # grouping by hash alone would silently lose a hash collision.
            connection.execute(f"INSERT INTO main.{_quoted(table)}({selected}) "
                               f"SELECT {selected} FROM raw.{_quoted(table)} "
                               f"GROUP BY {selected} ORDER BY {selected}")
            count = connection.execute("SELECT changes()").fetchone()[0]
            if not 0 <= count <= source_rows:
                raise ContactImportError("Contagem inconsistente na deduplicacao; parcial preservado.")
            connection.execute("INSERT INTO _contatos_tabelas VALUES (?,?,?,?)",
                               (table, source_rows, count, source_rows - count))
            _set_meta(connection, key, "complete")
    _event(progress, "table_built", table=table, rows=count, duplicates=source_rows - count)


def _build_indexes(connection, progress):
    for table, name, columns, unique in INDEXES:
        key = "index:" + name
        if _metadata(connection).get(key) == "complete":
            continue
        with _sql_progress(connection, progress, "building_index", table=table, index=name):
            try:
                with _transaction(connection):
                    connection.execute(f"CREATE {'UNIQUE ' if unique else ''}INDEX {_quoted(name)} "
                                       f"ON {_quoted(table)}({','.join(map(_quoted, columns))})")
                    _set_meta(connection, key, "complete")
            except sqlite3.IntegrityError:
                if unique:
                    raise ContactImportError("Colisao SHA-256 detectada: registros diferentes foram preservados no parcial.") from None
                raise
        _event(progress, "index_built", table=table, index=name)


def _check_integrity(connection, progress, full_check):
    check = "integrity_check" if full_check else "quick_check"
    with _sql_progress(connection, progress, "checking_integrity", check=check):
        for (result,) in connection.execute(f"PRAGMA main.{check}"):
            if result != "ok":
                raise ContactImportError("A verificacao do banco falhou; os arquivos foram preservados.")


def _verify(connection, progress, batch_size, full_check):
    _check_integrity(connection, progress, full_check)
    for table, columns in HEADERS.items():
        expected = connection.execute("SELECT linhas FROM _contatos_tabelas WHERE tabela=?", (table,)).fetchone()[0]
        selected = ",".join(map(_quoted, columns))
        count, last = 0, monotonic()
        with _sql_progress(connection, progress, "verifying_hashes", table=table, rows=expected):
            for row in connection.execute(f"SELECT hash,{selected} FROM {_quoted(table)} NOT INDEXED"):
                digest, *values = row
                if any(not isinstance(value, str) for value in values) or _record_hash(columns, values) != digest:
                    raise ContactImportError("Hash ou campos divergentes; o parcial nao foi publicado.")
                count += 1
                now = monotonic()
                if count % batch_size == 0 or now - last >= 20:
                    _event(progress, "rows_verified", table=table, rows=count, expected_rows=expected)
                    last = now
        if count != expected:
            raise ContactImportError("A contagem final diverge da carga; o parcial foi preservado.")
        _event(progress, "table_verified", table=table, rows=count)
    # SUM(1), unlike COUNT(*), cannot use SQLite's direct b-tree page-count
    # shortcut which can ignore INDEXED BY and pick a different index.
    for table, name, _columns, _unique in INDEXES:
        expected = connection.execute("SELECT linhas FROM _contatos_tabelas WHERE tabela=?", (table,)).fetchone()[0]
        with _sql_progress(connection, progress, "checking_index", table=table, index=name):
            count = connection.execute(f"SELECT coalesce(sum(1),0) FROM {_quoted(table)} "
                                       f"INDEXED BY {_quoted(name)}").fetchone()[0]
            if count != expected:
                raise ContactImportError("A contagem de um indice diverge da tabela; parcial preservado.")
        _event(progress, "index_verified", table=table, index=name, rows=count)
    with _transaction(connection):
        _set_meta(connection, "estado", "verified")
        _set_meta(connection, "verification", "full" if full_check else "quick-hashes-index-counts")


def _summary(connection, output):
    tables = {table: {"rows": count, "source_rows": source_rows, "duplicates": duplicates}
              for table, source_rows, count, duplicates in connection.execute(
                  "SELECT tabela,linhas_origem,linhas,duplicadas FROM _contatos_tabelas ORDER BY tabela")}
    if set(tables) != set(HEADERS):
        raise ContactImportError("O banco nao contem todas as tabelas esperadas.")
    return {"database": str(output), "tables": tables}


def _sync_file(path):
    with path.open("r+b") as stream:
        os.fsync(stream.fileno())


def _sync_directory(path):
    if os.name == "posix":
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _publish(partial, output):
    # Path.rename replaces existing destinations on POSIX. Linux's NOREPLACE
    # flag gives the same no-overwrite guarantee as Windows rename, atomically.
    if os.name == "nt":
        partial.rename(output)
    elif sys.platform.startswith("linux"):
        import ctypes
        library = ctypes.CDLL(None, use_errno=True)
        rename = getattr(library, "renameat2", None)
        if rename is None:
            raise ContactImportError("Publicacao atomica sem sobrescrita indisponivel; parcial verificado preservado.")
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        if rename(-100, os.fsencode(partial), -100, os.fsencode(output), 1):
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), str(output))
    else:
        raise ContactImportError("Publicacao sem sobrescrita exige Linux ou Windows; parcial verificado preservado.")


def import_contacts(input_dir, output, *, encoding="auto", source_encodings=None, batch_size=100000, cache_mib=512,
                    full_check=False, progress=None):
    """Load the two known exports into a portable, verified and indexed SQLite.

    Reuse the same paths and parsing options to resume. Per-source decoder
    overrides persist separately, so an untouched source may be corrected
    without changing the request or reloading a completed source. Sources are
    never removed; stage.sqlite and SQLite's sort directory remain in OUTPUT.work.
    """
    if type(batch_size) is not int or not 1 <= batch_size <= 1000000:
        raise ContactImportError("batch-size precisa estar entre 1 e 1000000.")
    if type(cache_mib) is not int or not 16 <= cache_mib <= 16384:
        raise ContactImportError("cache-mib precisa estar entre 16 e 16384 MiB.")
    if not isinstance(encoding, str) or not encoding:
        raise ContactImportError("Codificacao invalida.")
    if encoding != "auto":
        try:
            codecs.lookup(encoding)
        except LookupError:
            raise ContactImportError("Codificacao desconhecida.") from None
    if progress is not None and not callable(progress):
        raise ContactImportError("Callback de progresso invalido.")
    if type(full_check) is not bool:
        raise ContactImportError("full_check precisa ser booleano.")
    overrides = _source_encodings(source_encodings)
    root, output = _real_path(input_dir), _real_path(output)
    if not root.is_dir() or root == Path(root.anchor):
        raise ContactImportError("Escolha a pasta real que contem os dois CSVs.")
    if output == root or output.is_relative_to(root):
        raise ContactImportError("O banco deve ficar fora da pasta dos CSVs originais.")
    sources = {}
    for table, name in FILENAMES.items():
        path = root / name
        _regular(path)
        sources[table] = {"path": str(path), "signature": _signature(path)}
    request = _json({"input_dir": str(root), "output": str(output), "sources": sources,
                     "encoding": encoding, "delimiter": "|", "headers": HEADERS,
                     "hash": "sha256-canonical-fields-v1"})
    partial = output.with_name(output.name + ".parcial")
    workspace = output.with_name(output.name + ".work")
    temp_dir, stage_path = workspace / "tmp", workspace / "stage.sqlite"
    for path in (partial, workspace, temp_dir):
        _real_path(path)
    stage = final = None
    with _workspace_lock(output, workspace, temp_dir):
        failure = None
        try:
            if output.exists() or output.is_symlink():
                if partial.exists() or partial.is_symlink():
                    raise ContactImportError("Ha banco final e parcial simultaneamente; preserve ambos e confira o destino.")
                final = _open_completed(output, request)
                _validate_completed_encodings(final, overrides)
                if full_check:
                    _check_integrity(final, progress, True)
                result = _summary(final, output)
                _event(progress, "already_complete", **result)
                return result
            _assert_sources(sources)
            stage = _open_database(stage_path, "stage", request, temp_dir, cache_mib)
            selected_encodings = _prepare_source_encodings(
                stage, overrides, partial.exists() or partial.is_symlink())
            for table in HEADERS:
                try:
                    _load_source(stage, table, sources[table], selected_encodings.get(table, encoding), batch_size, progress)
                except ContactReadError as error:
                    raise ContactImportError(f"{FILENAMES[table]}: {error}") from None
            if stage.execute("SELECT count(*) FROM _contatos_fontes WHERE completo=0").fetchone()[0]:
                raise ContactImportError("A carga das fontes esta incompleta.")
            counts = dict(stage.execute("SELECT tabela,linhas FROM _contatos_fontes"))
            if _metadata(stage).get("estado") != "loaded":
                with _sql_progress(stage, progress, "checking_stage"):
                    for (result,) in stage.execute("PRAGMA quick_check"):
                        if result != "ok":
                            raise ContactImportError("A integridade da preparacao falhou; arquivos preservados.")
                    for table in HEADERS:
                        if stage.execute(f"SELECT count(*) FROM {_quoted(table)}").fetchone()[0] != counts[table]:
                            raise ContactImportError("A contagem da preparacao diverge dos checkpoints.")
                    with _transaction(stage):
                        _set_meta(stage, "estado", "loaded")
            encoding_metadata = _encoding_metadata(stage)
            stage.close()
            stage = None
            _sync_file(stage_path)
            final = _open_database(partial, "final", request, temp_dir, cache_mib)
            _save_encoding_metadata(final, encoding_metadata)
            meta = _metadata(final)
            needs_verification = meta.get("estado") != "verified" or (full_check and meta.get("verification") != "full")
            if needs_verification:
                final.execute("ATTACH DATABASE ? AS raw", (stage_path.resolve().as_uri() + "?mode=ro",))
                final.execute("PRAGMA raw.cache_size=-16384")
                for table in HEADERS:
                    _build_table(final, table, counts[table], progress)
                    _assert_sources(sources)
                _build_indexes(final, progress)
                final.execute("DETACH DATABASE raw")
                _assert_sources(sources)
                _verify(final, progress, batch_size, full_check)
            _assert_sources(sources)
            result = _summary(final, output)
            final.close()
            final = None
            _sync_file(partial)
            _sync_directory(output.parent)
            _publish(partial, output)
            _sync_directory(output.parent)
            _event(progress, "complete", **result)
            return result
        except BaseException as error:
            failure = error
            raise
        finally:
            _cleanup_all([connection.close for connection in (stage, final) if connection is not None], failure)
