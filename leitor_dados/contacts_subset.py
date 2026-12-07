"""Copy independent DDD/UF subsets from a stopped contacts database, read-only."""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
import sqlite3

from .contacts_import import (
    HEADERS, MAX_ROW_BYTES, ContactImportError, _build_indexes, _build_table,
    _cleanup, _cleanup_all, _event, _identify, _json, _metadata, _open_completed,
    _open_database, _publish, _quoted, _real_path, _regular, _save_encoding_metadata,
    _set_meta, _signature, _sql_progress, _summary, _sync_directory, _sync_file,
    _transaction, _verify, _workspace_lock,
)


BATCH_BYTES = 16 * 1024**2


class ContactSubsetError(ValueError):
    pass


def _assert_source(path, expected):
    _regular(path)
    if _signature(path) != expected:
        raise ContactSubsetError("O banco de origem mudou; recorte interrompido e arquivos preservados.")
    if any(Path(str(path) + suffix).exists() or Path(str(path) + suffix).is_symlink()
           for suffix in ("-journal", "-wal", "-shm")):
        raise ContactSubsetError("Feche a origem e preserve seus arquivos journal/WAL/SHM antes de recortar.")


def _source_schema(connection):
    entries = list(connection.execute("PRAGMA main.table_list"))
    if any(row[2] in {"view", "virtual", "shadow"} and not row[1].startswith("sqlite_") for row in entries):
        raise ContactSubsetError("A origem nao pode conter views ou tabelas virtuais.")
    if connection.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger' LIMIT 1").fetchone():
        raise ContactSubsetError("A origem nao pode conter triggers.")
    for table, columns in HEADERS.items():
        entry = next((row for row in entries if row[0] == "main" and row[1] == table), None)
        actual = [(row[1], row[2].upper(), row[3], row[5], row[6])
                  for row in connection.execute(f"PRAGMA main.table_xinfo({_quoted(table)})")]
        expected = [("hash", "BLOB", 1, 0, 0)] + [(name, "TEXT", 1, 0, 0) for name in columns]
        if entry is None or entry[2] != "table" or entry[4] != 0 or actual != expected:
            raise ContactSubsetError("A origem nao possui as tabelas TEXT de contatos no esquema esperado.")
    meta = _metadata(connection)
    if meta.get("formato") != "1":
        raise ContactSubsetError("Versao de origem nao suportada.")
    if meta.get("kind") == "stage" and meta.get("estado") == "loaded":
        complete = dict(connection.execute("SELECT tabela,completo FROM _contatos_fontes"))
        if set(complete) != set(HEADERS) or any(value != 1 for value in complete.values()):
            raise ContactSubsetError("A carga da origem ainda nao foi concluida.")
    elif meta.get("kind") != "final" or meta.get("estado") != "verified":
        raise ContactSubsetError("Use uma preparacao carregada e conferida ou um banco final verificado.")
    maximum = {}
    for table in HEADERS:
        first = connection.execute(f"SELECT rowid FROM {_quoted(table)} ORDER BY rowid LIMIT 1").fetchone()
        last = connection.execute(f"SELECT rowid FROM {_quoted(table)} ORDER BY rowid DESC LIMIT 1").fetchone()
        if first is not None and first[0] < 1:
            raise ContactSubsetError("A origem contem identificadores internos fora do formato esperado.")
        maximum[table] = last[0] if last else 0
    return maximum


def _initialize(stage, maximum):
    with _transaction(stage):
        stage.execute("CREATE TABLE IF NOT EXISTS _recorte_progresso(tabela TEXT PRIMARY KEY,"
                      "ultimo_rowid INTEGER NOT NULL,maior_rowid INTEGER NOT NULL,"
                      "candidatos INTEGER NOT NULL,completo INTEGER NOT NULL)")
        for table, upper in maximum.items():
            stage.execute("INSERT OR IGNORE INTO _recorte_progresso VALUES (?,0,?,0,?)", (table, upper, int(upper == 0)))
            if upper == 0:
                stage.execute("UPDATE _contatos_fontes SET completo=1 WHERE tabela=?", (table,))
    for table, last, upper, candidates, complete in stage.execute("SELECT * FROM _recorte_progresso"):
        if (table not in maximum or upper != maximum[table] or not 0 <= last <= upper
                or candidates < 0 or bool(complete) != (last == upper)):
            raise ContactSubsetError("Checkpoint do recorte inconsistente; arquivos preservados.")


def _scan(source, stage, path, signature, table, field, target, batch_ids, progress):
    last, maximum, candidates, complete = stage.execute(
        "SELECT ultimo_rowid,maior_rowid,candidatos,completo FROM _recorte_progresso WHERE tabela=?", (table,)).fetchone()
    _event(progress, "subset_started", table=table, ultimo_rowid=last, maior_rowid=maximum, matched_rows=candidates)
    columns = HEADERS[table]
    selected = "rowid,hash," + ",".join(map(_quoted, columns))
    statement = f"INSERT INTO {_quoted(table)} VALUES ({','.join('?' for _ in range(len(columns) + 1))})"
    while not complete:
        _assert_source(path, signature)
        upper = min(last + batch_ids, maximum)
        checkpoint, batch, payload_bytes = upper, [], 0
        with _sql_progress(source, progress, "subset_scanning", table=table, de=last + 1,
                           ate=upper, maior_rowid=maximum, matched_rows=candidates):
            cursor = source.execute(f"SELECT {selected} FROM {_quoted(table)} NOT INDEXED "
                                    f"WHERE rowid>? AND rowid<=? AND {_quoted(field)}=? ORDER BY rowid",
                                    (last, upper, target))
            failure = None
            try:
                for record_id, digest, *values in cursor:
                    if any(not isinstance(value, str) for value in values):
                        raise ContactSubsetError("Registro selecionado contem campos que nao sao texto.")
                    payload = _json(dict(zip(columns, values))).encode("utf-8")
                    if len(payload) > MAX_ROW_BYTES or hashlib.sha256(payload).digest() != digest:
                        raise ContactSubsetError("Hash ou tamanho de registro selecionado invalido; recorte nao publicado.")
                    if batch and payload_bytes + len(payload) + 32 > BATCH_BYTES:
                        break
                    batch.append((digest, *values))
                    payload_bytes += len(payload) + 32
                    checkpoint = record_id
                else:
                    checkpoint = upper  # Also advance empty ranges and unmatched tails.
            except BaseException as error:
                failure = error
                raise
            finally:
                _cleanup(cursor.close, failure)
            _assert_source(path, signature)
            complete = int(checkpoint == maximum)
            with _transaction(stage):
                if batch:
                    stage.executemany(statement, batch)
                stage.execute("UPDATE _recorte_progresso SET ultimo_rowid=?,candidatos=?,completo=? WHERE tabela=?",
                              (checkpoint, candidates + len(batch), complete, table))
                stage.execute("UPDATE _contatos_fontes SET linhas=?,completo=? WHERE tabela=?",
                              (candidates + len(batch), complete, table))
        last, candidates = checkpoint, candidates + len(batch)
        _event(progress, "subset_committed", table=table, ultimo_rowid=last, maior_rowid=maximum,
               percent_ids=round(100 * last / maximum, 2) if maximum else 100,
               matched_rows=candidates)


def _check_filters(connection, ddd, uf, progress):
    for table, field, target in (("telefones", "ddd", ddd), ("enderecos", "uf", uf)):
        with _sql_progress(connection, progress, "checking_subset_filters", table=table):
            if connection.execute(f"SELECT 1 FROM {_quoted(table)} NOT INDEXED "
                                  f"WHERE {_quoted(field)}<>? LIMIT 1", (target,)).fetchone():
                raise ContactSubsetError("O recorte contem registros fora dos filtros; parcial preservado.")
    with _transaction(connection):
        _set_meta(connection, "recorte_filtros_verificados", "1")


def export_contacts(source, output, *, ddd="61", uf="DF", batch_ids=100000, cache_mib=1024, progress=None):
    """Export exact DDD phones and exact UF addresses, independently, resuming safely."""
    if not isinstance(ddd, str) or re.fullmatch(r"[0-9]{2}", ddd) is None:
        raise ContactSubsetError("DDD deve conter dois digitos ASCII em texto.")
    if not isinstance(uf, str) or re.fullmatch(r"[A-Z]{2}", uf) is None:
        raise ContactSubsetError("UF deve conter duas letras maiusculas.")
    if type(batch_ids) is not int or not 1 <= batch_ids <= 1000000:
        raise ContactSubsetError("batch-ids precisa estar entre 1 e 1000000.")
    if type(cache_mib) is not int or not 16 <= cache_mib <= 16384:
        raise ContactSubsetError("cache-mib precisa estar entre 16 e 16384 MiB.")
    if progress is not None and not callable(progress):
        raise ContactSubsetError("Callback de progresso invalido.")
    try:
        source, output = _real_path(source), _real_path(output)
        if output == source or output.is_relative_to(source.parent):
            raise ContactSubsetError("O destino precisa ficar fora da pasta de trabalho da origem.")
        _identify(source)
        signature = _signature(source)
        _assert_source(source, signature)
    except ContactImportError as error:
        raise ContactSubsetError(str(error)) from None
    with source.open("rb") as stream:
        header = stream.read(20)
    if header[18:20] != b"\x01\x01":
        raise ContactSubsetError("A origem deve estar fechada e consolidada em journal_mode=DELETE.")
    partial = output.with_name(output.name + ".parcial")
    workspace = output.with_name(output.name + ".work")
    temp_dir, stage_path = workspace / "tmp", workspace / "stage.sqlite"
    for path in (partial, workspace, temp_dir):
        _real_path(path)
    original = stage = final = None
    try:
        with _workspace_lock(output, workspace, temp_dir):
            failure = None
            try:
                original = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, isolation_level=None)
                original.execute("PRAGMA trusted_schema=OFF")
                original.execute("PRAGMA query_only=ON")
                original.execute(f"PRAGMA cache_size=-{min(cache_mib * 1024, 262144)}")
                if hasattr(original, "setlimit"):
                    original.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_ROW_BYTES)
                original.execute("BEGIN")
                maximum = _source_schema(original)
                _assert_source(source, signature)
                source_hash = hashlib.sha256(str(source).encode("utf-8")).hexdigest()
                request = _json({"recorte": "contacts-ddd-uf-v1", "source_path_sha256": source_hash,
                                 "source_signature": signature, "maximum_rowids": maximum,
                                 "ddd": ddd, "uf": uf, "headers": HEADERS,
                                 "hash": "sha256-canonical-fields-v1"})
                if output.exists() or output.is_symlink():
                    if partial.exists() or partial.is_symlink():
                        raise ContactSubsetError("Ha banco final e parcial simultaneamente; preserve ambos.")
                    final = _open_completed(output, request)
                    if _metadata(final).get("recorte_filtros_verificados") != "1":
                        raise ContactSubsetError("O banco final nao possui verificacao dos filtros do recorte.")
                    result = {**_summary(final, output), "ddd": ddd, "uf": uf}
                    _event(progress, "complete", already_complete=True, **result)
                    return result
                stage = _open_database(stage_path, "stage", request, temp_dir, cache_mib)
                _initialize(stage, maximum)
                for table, field, target in (("telefones", "ddd", ddd), ("enderecos", "uf", uf)):
                    _scan(original, stage, source, signature, table, field, target, batch_ids, progress)
                counts = dict(stage.execute("SELECT tabela,candidatos FROM _recorte_progresso"))
                if _metadata(stage).get("estado") != "loaded":
                    with _sql_progress(stage, progress, "checking_subset_stage"):
                        for table in HEADERS:
                            if stage.execute(f"SELECT count(*) FROM {_quoted(table)}").fetchone()[0] != counts[table]:
                                raise ContactSubsetError("Contagem do recorte diverge do checkpoint; arquivos preservados.")
                        with _transaction(stage):
                            _set_meta(stage, "estado", "loaded")
                stage.close()
                stage = None
                _sync_file(stage_path)
                final = _open_database(partial, "final", request, temp_dir, cache_mib)
                _save_encoding_metadata(final, {"recorte_ddd": ddd, "recorte_uf": uf, "recorte_origem_sha256": source_hash})
                if _metadata(final).get("estado") != "verified":
                    final.execute("ATTACH DATABASE ? AS raw", (stage_path.as_uri() + "?mode=ro",))
                    final.execute("PRAGMA raw.cache_size=-16384")
                    for table in HEADERS:
                        _build_table(final, table, counts[table], progress)
                        _assert_source(source, signature)
                    _build_indexes(final, progress)
                    final.execute("DETACH DATABASE raw")
                    _verify(final, progress, batch_ids, False)
                if _metadata(final).get("recorte_filtros_verificados") != "1":
                    _check_filters(final, ddd, uf, progress)
                _assert_source(source, signature)
                result = {**_summary(final, output), "ddd": ddd, "uf": uf}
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
                _cleanup_all([connection.close for connection in (stage, final, original) if connection is not None], failure)
    except ContactImportError as error:
        raise ContactSubsetError(str(error)) from None
