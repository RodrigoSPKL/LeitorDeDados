"""Materialize complete outer combinations into one portable physical SQLite."""
from __future__ import annotations

from pathlib import Path
import shutil
import sqlite3
from time import monotonic

from .contacts_import import (
    ContactImportError, _check_integrity, _cleanup, _cleanup_all, _event, _json,
    _metadata, _publish, _quoted, _real_path, _regular, _set_meta, _signature, _sql_progress,
    _sync_directory, _sync_file, _transaction, _workspace_lock,
)
from .unified_schema import (
    OUTPUT_COLUMNS, OUTPUT_TYPES, SOURCE_FIELDS, SOURCE_KEYS, UnifiedError,
    join_key, projection, row_hash, validate_source_row,
)
from .unified_sources import UnifiedSources


UnificationError = UnifiedError
APPLICATION_ID = 0x4C44554E
ROLES = {"auxilio": "a", "telefones": "p", "enderecos": "e"}
INDEX_NAME = "idx_registros_documento"


def _identify(path):
    _regular(path)
    with path.open("rb") as stream:
        header = stream.read(100)
    if header[:16] != b"SQLite format 3\0" or int.from_bytes(header[68:72], "big") != APPLICATION_ID:
        raise UnifiedError("O destino existente pertence a outro programa; nada foi sobrescrito.")


def _open(path, kind, request, temp_dir, cache_mib, *, readonly=False):
    create = not path.exists()
    if not create:
        _identify(path)
    for suffix in ("-wal", "-shm"):
        if Path(str(path) + suffix).exists() or Path(str(path) + suffix).is_symlink():
            raise UnifiedError("Feche os bancos de trabalho; preserve arquivos WAL/SHM.")
    journal = Path(str(path) + "-journal")
    if journal.exists() or journal.is_symlink():
        _regular(journal)
        if create or readonly:
            raise UnifiedError("Ha journal pendente; preserve os arquivos e retome o parcial normalmente.")
    uri = path.as_uri() + ("?mode=ro" if readonly else "?mode=rwc")
    connection = sqlite3.connect(uri, uri=True, isolation_level=None)
    try:
        connection.execute("PRAGMA trusted_schema=OFF")
        if readonly:
            connection.execute("PRAGMA query_only=ON")
        else:
            connection.execute("PRAGMA journal_mode=DELETE")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute(f"PRAGMA cache_size=-{cache_mib * 1024}")
            connection.execute("PRAGMA temp_store=FILE")
            selected = connection.execute("PRAGMA temp_store_directory").fetchone()
            if not selected or Path(selected[0]).resolve() != temp_dir:
                raise UnifiedError("SQLite nao confirmou a pasta temporaria no destino.")
        if create:
            with _transaction(connection):
                connection.execute(f"PRAGMA application_id={APPLICATION_ID}")
                connection.execute("CREATE TABLE _contatos_meta(chave TEXT PRIMARY KEY,valor TEXT NOT NULL)")
                for key, value in (("formato", "1"), ("kind", kind), ("request", request), ("estado", "building")):
                    _set_meta(connection, key, value)
                if kind == "final":
                    fields = ",".join(f"{_quoted(name)} {OUTPUT_TYPES[name]}{' NOT NULL' if name == 'documento' else ''}"
                                      for name in OUTPUT_COLUMNS)
                    connection.execute(f"CREATE TABLE registros(id INTEGER PRIMARY KEY,hash BLOB NOT NULL CHECK(length(hash)=32),{fields})")
                    connection.execute("CREATE TABLE _unified_progress(branch TEXT PRIMARY KEY,ultimo_rowid INTEGER NOT NULL,"
                                       "maior_rowid INTEGER NOT NULL,linhas INTEGER NOT NULL)")
        else:
            meta = _metadata(connection)
            if meta.get("formato") != "1" or meta.get("kind") != kind or meta.get("request") != request:
                raise UnifiedError("As origens ou configuracao diferem deste trabalho; escolha outro destino.")
        return connection
    except BaseException as error:
        _cleanup(connection.close, error)
        raise


def _space(directory, minimum, progress, phase):
    current = directory
    while not current.exists():
        current = current.parent
    free = shutil.disk_usage(current).free
    _event(progress, "unified_disk_space", operation=phase, free_bytes=free, minimum_free_bytes=minimum)
    if free < minimum:
        raise UnifiedError("Espaco livre inferior ao piso de planejamento; arquivos existentes preservados.")


def _existing_size(path):
    if not path.exists():
        return 0
    _identify(path)  # Only our own files may reduce the remaining-space floor.
    return path.stat().st_size


def _bind_stage(connection, signature):
    expected = _json(signature)
    previous = _metadata(connection).get("stage_signature")
    if previous is not None:
        if previous != expected:
            raise UnifiedError("A preparacao verificada mudou desde o primeiro lote; parcial preservado.")
        return
    if (connection.execute("SELECT 1 FROM registros LIMIT 1").fetchone()
            or connection.execute("SELECT 1 FROM _unified_progress LIMIT 1").fetchone()):
        raise UnifiedError("O parcial existente nao possui identidade da preparacao; arquivos preservados.")
    with _transaction(connection):
        _set_meta(connection, "stage_signature", expected)


def _source_select(role):
    if role == "auxilio":
        values = [f"s.{_quoted(name)}" if name != "arquivo_origem" else "f.arquivo" for name in SOURCE_FIELDS[role]]
        origin = "source_aux.registros_uf AS s NOT INDEXED LEFT JOIN source_aux.fontes AS f ON f.id=s.fonte_id"
        identifier = "s.id"
    else:
        values = [f"s.{_quoted(name)}" for name in SOURCE_FIELDS[role]]
        origin = f"source_cont.{_quoted(role)} AS s NOT INDEXED"
        identifier = "s.rowid"
    key = f"join_key(s.{_quoted(SOURCE_KEYS[role])})"
    return f"SELECT {identifier},{key},s.hash,{','.join(values)} FROM {origin} ORDER BY 2,1"


def _stage_source(connection, role, count, sources, progress, *, verify_completed=False):
    table = ROLES[role]
    meta = _metadata(connection)
    if meta.get("staged:" + role) != "complete":
        with _sql_progress(connection, progress, "staging_source", table=role, source_rows=count):
            with _transaction(connection):
                fields = ",".join(f"{_quoted(name)} {'INTEGER' if name == 'fonte_id' else 'TEXT'}" for name in SOURCE_FIELDS[role])
                connection.execute(f"CREATE TABLE {_quoted(table)}(source_id INTEGER NOT NULL,key TEXT,source_hash BLOB NOT NULL,{fields})")
                connection.execute(f"INSERT INTO {_quoted(table)} {_source_select(role)}")
                actual = connection.execute("SELECT changes()").fetchone()[0]
                if actual != count:
                    raise UnifiedError("Contagem da origem diverge do planejamento; preparacao preservada.")
                _set_meta(connection, "staged:" + role, "complete")
        _event(progress, "staged_source", table=role, rows=count)
    sources.assert_unchanged()
    if verify_completed or _metadata(connection).get("verified:" + role) != "complete":
        columns = ",".join(map(_quoted, SOURCE_FIELDS[role]))
        checked, payload_bytes, last = 0, 0, monotonic()
        position = SOURCE_FIELDS[role].index(SOURCE_KEYS[role])
        with _sql_progress(connection, progress, "verifying_source", table=role, source_rows=count):
            for source_id, key, digest, *values in connection.execute(
                    f"SELECT source_id,key,source_hash,{columns} FROM {_quoted(table)} NOT INDEXED"):
                validate_source_row(role, source_id, digest, values)
                if key != join_key(values[position]):
                    raise UnifiedError("Chave da preparacao diverge do documento original.")
                if role == "auxilio":
                    data = dict(zip(SOURCE_FIELDS[role], values))
                    if sources.fontes.get(data["fonte_id"]) != data["arquivo_origem"]:
                        raise UnifiedError("Arquivo de origem do auxilio diverge do catalogo.")
                payload_bytes += sum(len(value.encode("utf-8")) if isinstance(value, str) else 8 for value in values)
                checked += 1
                if checked % 100000 == 0 or monotonic() - last >= 20:
                    _event(progress, "source_rows_verified", table=role, rows=checked, source_rows=count)
                    last = monotonic()
            if checked != count:
                raise UnifiedError("Contagem da preparacao inconsistente.")
            with _transaction(connection):
                _set_meta(connection, "verified:" + role, "complete")
                _set_meta(connection, "payload_bytes:" + role, payload_bytes)
        sources.assert_unchanged()
    for name, fields, unique in ((f"idx_{table}_key", "key", False), (f"idx_{table}_source_id", "source_id", True)):
        if _metadata(connection).get("index:" + name) == "complete":
            continue
        with _sql_progress(connection, progress, "indexing_source", table=role, index=name):
            with _transaction(connection):
                connection.execute(f"CREATE {'UNIQUE ' if unique else ''}INDEX {_quoted(name)} ON {_quoted(table)}({fields})")
                _set_meta(connection, "index:" + name, "complete")


def _branch(role):
    if role == "auxilio":
        aliases = {"auxilio": "a", "telefones": "p", "enderecos": "e"}
        origin = ("raw.a AS a LEFT JOIN raw.p AS p ON a.key IS NOT NULL AND p.key=a.key "
                  "LEFT JOIN raw.e AS e ON a.key IS NOT NULL AND e.key=a.key")
        condition = "a.rowid>? AND a.rowid<=?"
    elif role == "telefones":
        aliases = {"auxilio": None, "telefones": "p", "enderecos": "e"}
        origin = "raw.p AS p LEFT JOIN raw.e AS e ON p.key IS NOT NULL AND e.key=p.key"
        condition = ("p.rowid>? AND p.rowid<=? AND (p.key IS NULL OR NOT EXISTS "
                     "(SELECT 1 FROM raw.a AS previous WHERE previous.key=p.key))")
    else:
        aliases = {"auxilio": None, "telefones": None, "enderecos": "e"}
        origin = "raw.e AS e"
        condition = ("e.rowid>? AND e.rowid<=? AND (e.key IS NULL OR (NOT EXISTS "
                     "(SELECT 1 FROM raw.a AS previous WHERE previous.key=e.key) AND NOT EXISTS "
                     "(SELECT 1 FROM raw.p AS previous WHERE previous.key=e.key)))")
    expressions = ",".join(projection(role, aliases))
    fields = ",".join(map(_quoted, OUTPUT_COLUMNS))
    return f"INSERT INTO registros(hash,{fields}) SELECT unified_hash({expressions}),{expressions} FROM {origin} WHERE {condition}"


def _materialize(connection, role, maximum, expected, batch_ids, sources, progress):
    with _transaction(connection):
        connection.execute("INSERT OR IGNORE INTO _unified_progress VALUES (?,0,?,0)", (role, maximum))
    last, saved_maximum, branch_rows = connection.execute(
        "SELECT ultimo_rowid,maior_rowid,linhas FROM _unified_progress WHERE branch=?", (role,)).fetchone()
    if saved_maximum != maximum or not 0 <= last <= maximum or branch_rows < 0:
        raise UnifiedError("Checkpoint da unificacao inconsistente.")
    statement = _branch(role)
    while last < maximum:
        sources.assert_unchanged()
        upper = min(last + batch_ids, maximum)
        with _sql_progress(connection, progress, "unifying", table=role, source_rows=maximum):
            with _transaction(connection):
                connection.execute(statement, (last, upper))
                added = connection.execute("SELECT changes()").fetchone()[0]
                connection.execute("UPDATE _unified_progress SET ultimo_rowid=?,linhas=? WHERE branch=?",
                                   (upper, branch_rows + added, role))
                total = connection.execute("SELECT coalesce(sum(linhas),0) FROM _unified_progress").fetchone()[0]
                if total > expected:
                    raise UnifiedError("A unificacao excedeu a contagem planejada; parcial preservado.")
        last, branch_rows = upper, branch_rows + added
        _event(progress, "unified_committed", branch=role, ultimo_rowid=last, maior_rowid=maximum,
               rows=total, branch_rows=branch_rows)
    sources.assert_unchanged()


def _index_and_verify(connection, expected, progress):
    if _metadata(connection).get("index:" + INDEX_NAME) != "complete":
        with _sql_progress(connection, progress, "building_unified_index", index=INDEX_NAME):
            with _transaction(connection):
                connection.execute(f"CREATE INDEX {INDEX_NAME} ON registros(documento)")
                _set_meta(connection, "index:" + INDEX_NAME, "complete")
    _check_integrity(connection, progress, False)
    schema = [(row[1], row[2].upper()) for row in connection.execute("PRAGMA table_info(registros)")]
    if schema != [("id", "INTEGER"), ("hash", "BLOB"), *((name, OUTPUT_TYPES[name]) for name in OUTPUT_COLUMNS)]:
        raise UnifiedError("Esquema da tabela unificada divergente.")
    count, last = 0, monotonic()
    fields = ",".join(map(_quoted, OUTPUT_COLUMNS))
    with _sql_progress(connection, progress, "verifying_unified_rows", source_rows=expected):
        for digest, *values in connection.execute(f"SELECT hash,{fields} FROM registros NOT INDEXED"):
            if row_hash(values) != digest:
                raise UnifiedError("Hash da linha unificada divergente; parcial nao publicado.")
            count += 1
            if count % 100000 == 0 or monotonic() - last >= 20:
                _event(progress, "unified_rows_verified", rows=count, expected_rows=expected)
                last = monotonic()
    if count != expected:
        raise UnifiedError("Contagem fisica da unificacao difere do planejamento.")
    with _sql_progress(connection, progress, "checking_unified_index", index=INDEX_NAME):
        indexed = connection.execute(f"SELECT coalesce(sum(1),0) FROM registros INDEXED BY {INDEX_NAME}").fetchone()[0]
        if indexed != expected:
            raise UnifiedError("Contagem do indice da unificacao divergente.")
    with _transaction(connection):
        _set_meta(connection, "rows", count)
        _set_meta(connection, "estado", "verified")


def unify_databases(auxilio, contatos, output, *, batch_ids=1000, cache_mib=1024,
                    plan_only=False, max_rows=None, progress=None):
    """Plan, stage and append every exact-key outer combination without source writes."""
    if type(batch_ids) is not int or not 1 <= batch_ids <= 1000000:
        raise UnifiedError("batch-ids precisa estar entre 1 e 1000000.")
    if type(cache_mib) is not int or not 16 <= cache_mib <= 16384:
        raise UnifiedError("cache-mib precisa estar entre 16 e 16384 MiB.")
    if type(plan_only) is not bool or max_rows is not None and (type(max_rows) is not int or max_rows < 0):
        raise UnifiedError("Opcoes de planejamento invalidas.")
    if progress is not None and not callable(progress):
        raise UnifiedError("Callback de progresso invalido.")
    try:
        with UnifiedSources(auxilio, contatos) as sources:
            plan = sources.plan(progress=progress)
            identity, paths, counts = sources.identity, dict(sources.paths), dict(sources.counts)
            sources.assert_unchanged()
        expected = plan["expected_rows"]
        if expected > 2**63 - 1 or max_rows is not None and expected > max_rows:
            raise UnifiedError("A contagem planejada excede o limite solicitado ou suportado.")
        _event(progress, "unified_plan", **plan)
        if plan_only:
            _event(progress, "plan_complete", **plan)
            return plan
        output = _real_path(output)
        partial = output.with_name(output.name + ".parcial")
        workspace = output.with_name(output.name + ".work")
        temp_dir, stage_path = workspace / "tmp", workspace / "stage.sqlite"
        for path in (partial, workspace, temp_dir):
            _real_path(path)
        if any(path == original for path in (output, partial, stage_path) for original in paths.values()):
            raise UnifiedError("O destino nao pode substituir nenhuma origem.")
        request = _json({"unification": "exact-nonblank-outer-v1", "sources": identity,
                         "output_columns": OUTPUT_COLUMNS, "expected_rows": expected})
        if output.exists() or output.is_symlink():
            if partial.exists() or partial.is_symlink():
                raise UnifiedError("Ha final e parcial simultaneamente; preserve ambos.")
            completed = _open(output, "final", request, temp_dir, cache_mib, readonly=True)
            failure = None
            try:
                if _metadata(completed).get("estado") != "verified" or int(_metadata(completed).get("rows", "-1")) != expected:
                    raise UnifiedError("O destino existente nao possui verificacao completa.")
                result = {"database": str(output), "rows": expected, "plan": plan}
                _event(progress, "complete", already_complete=True, **result)
                return result
            except BaseException as error:
                failure = error
                raise
            finally:
                _cleanup(completed.close, failure)
        source_bytes = sum(path.stat().st_size for path in paths.values())
        remaining_output = max(0, expected * 64 - _existing_size(partial))
        remaining_stage = max(0, source_bytes - _existing_size(stage_path))
        _space(output.parent, remaining_output + remaining_stage, progress, "before_staging")
        with _workspace_lock(output, workspace, temp_dir):
            stage = final = None
            failure = None
            try:
                with UnifiedSources(auxilio, contatos) as sources:
                    if sources.identity != identity:
                        raise UnifiedError("Uma origem mudou depois do planejamento.")
                    stage = _open(stage_path, "stage", request, temp_dir, cache_mib)
                    final = _open(partial, "final", request, temp_dir, cache_mib)
                    stage_bound = _metadata(final).get("stage_signature") is not None
                    if stage_bound:
                        _bind_stage(final, _signature(stage_path))
                    stage.create_function("join_key", 1, join_key, deterministic=True)
                    stage.execute("ATTACH DATABASE ? AS source_aux", (paths["auxilio"].as_uri() + "?mode=ro",))
                    stage.execute("ATTACH DATABASE ? AS source_cont", (paths["contatos"].as_uri() + "?mode=ro",))
                    stage.execute("PRAGMA source_aux.cache_size=-16384")
                    stage.execute("PRAGMA source_cont.cache_size=-16384")
                    for role in ROLES:
                        _stage_source(stage, role, counts[role], sources, progress,
                                      verify_completed=not stage_bound)
                    stage.execute("DETACH DATABASE source_aux")
                    stage.execute("DETACH DATABASE source_cont")
                    meta = _metadata(stage)
                    average = sum(int(meta["payload_bytes:" + role]) / max(counts[role], 1) for role in ROLES)
                    _event(progress, "unified_size_estimate", estimated_payload_bytes=round(expected * (average + 128)),
                           basis="source_average_payload_all_roles_per_row_not_a_guarantee")
                    stage.close()
                    stage = None
                    _sync_file(stage_path)
                    stage_signature = _signature(stage_path)
                    _bind_stage(final, stage_signature)
                    _space(output.parent, max(0, expected * 64 - partial.stat().st_size), progress, "after_staging")
                    if _metadata(final).get("estado") != "verified":
                        hash_errors = []

                        def unified_hash(*values):
                            try:
                                return row_hash(values)
                            except (UnifiedError, KeyboardInterrupt) as error:
                                if not hash_errors:
                                    hash_errors.append(error)
                                raise

                        final.create_function("unified_hash", -1, unified_hash, deterministic=True)
                        final.execute("ATTACH DATABASE ? AS raw", (stage_path.as_uri() + "?mode=ro",))
                        final.execute("PRAGMA raw.cache_size=-16384")
                        for role in ROLES:
                            try:
                                _materialize(final, role, counts[role], expected, batch_ids, sources, progress)
                            except sqlite3.Error:
                                if hash_errors:
                                    raise hash_errors[0] from None
                                raise
                        final.execute("DETACH DATABASE raw")
                    _index_and_verify(final, expected, progress)
                    _bind_stage(final, _signature(stage_path))
                    sources.assert_unchanged()
                    result = {"database": str(output), "rows": expected, "plan": plan}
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
    except ContactImportError as error:
        raise UnifiedError(str(error)) from None
