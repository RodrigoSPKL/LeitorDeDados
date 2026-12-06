"""Build a portable, indexed UF subset without writing to the original catalog."""
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
from time import monotonic

from .consolidate import APPLICATION_ID as SOURCE_ID, MAX_ROW_BYTES, _json, _regular, _signature


APPLICATION_ID = 0x4C445546
FIELDS = ("campo01", "campo02", "cpf", "nome", "campo05", "uf", "campo07", "municipio",
          "campo09", "campo10", "campo11", "campo12", "campo13", "campo14", "campo15", "valor")


class SubsetError(ValueError):
    pass


def _event(progress, stage, **values):
    if progress:
        progress({"stage": stage, **values})


@contextmanager
def _lock(path):
    if path.exists():
        _regular(path)
    with path.open("a+b") as stream:
        if path.stat().st_size == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SubsetError("Outro extrator mantém esse destino reservado.") from None
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _offline(path):
    _regular(path)
    if any(Path(str(path) + suffix).exists() for suffix in ("-journal", "-wal", "-shm")):
        raise SubsetError("A origem precisa estar parada e consolidada, sem journal/WAL pendente. Não apague esses arquivos.")


def _meta(connection):
    return dict(connection.execute("SELECT chave,valor FROM configuracao"))


def _validate_output(connection, expected):
    if connection.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID:
        raise SubsetError("O destino existente pertence a outro programa; nada foi sobrescrito.")
    values = _meta(connection)
    if values.get("origem") != expected or values.get("formato") != "1":
        raise SubsetError("A origem, UF ou formato mudou. Preserve o recorte existente e escolha outro destino.")
    return values


def _open_output(path, expected, uf, maximum):
    create = not path.exists()
    if not create:
        _regular(path)
        # Identify our own partial before allowing SQLite to recover a hot journal.
        with path.open("rb") as stream:
            header = stream.read(100)
        if header[:16] != b"SQLite format 3\0" or int.from_bytes(header[68:72], "big") != APPLICATION_ID:
            raise SubsetError("O parcial existente pertence a outro programa; nada foi sobrescrito.")
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA synchronous=EXTRA")
        connection.execute("PRAGMA cache_size=-65536")
        if not create:
            _validate_output(connection, expected)
        if create:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(f"PRAGMA application_id={APPLICATION_ID}")
            connection.execute("CREATE TABLE configuracao(chave TEXT PRIMARY KEY,valor TEXT NOT NULL)")
            connection.execute("CREATE TABLE fontes(id INTEGER PRIMARY KEY,arquivo TEXT NOT NULL)")
            columns = ",".join(f'"{name}" TEXT NOT NULL' for name in FIELDS)
            connection.execute(f'''CREATE TABLE registros_uf(
                id INTEGER PRIMARY KEY, hash BLOB NOT NULL CHECK(length(hash)=32),
                fonte_id INTEGER NOT NULL, tabela_origem TEXT, dados_original TEXT NOT NULL,
                {columns}, CHECK(uf='{uf}'))''')
            connection.executemany("INSERT INTO configuracao VALUES (?,?)", [
                ("formato", "1"), ("origem", expected), ("uf", uf), ("estado", "extraindo"),
                ("ultimo_id", "0"), ("maior_id", str(maximum)), ("registros", "0"), ("candidatos", "0")])
            connection.commit()
        return connection
    except BaseException:
        connection.close()
        raise


def _fields(payload, uf, record_id):
    try:
        value = json.loads(payload)
    except (ValueError, TypeError):
        raise SubsetError(f"JSON inválido no registro {record_id}; extração interrompida.") from None
    text = value.get("texto") if isinstance(value, dict) else None
    if not isinstance(text, str):
        return None
    fields = text.split("|", 16)
    if len(fields) != 16 or fields[5] != uf:
        return None
    return tuple(fields)


def _verify(connection, uf, expected, progress):
    _event(progress, "verifying_subset", registros=expected)
    for (result,) in connection.execute("PRAGMA integrity_check"):
        if result != "ok":
            raise SubsetError("A integridade do recorte falhou; o arquivo parcial foi preservado.")
    count = 0
    fields_sql = ",".join('"' + name + '"' for name in FIELDS)
    for row in connection.execute(f"SELECT id,hash,dados_original,{fields_sql} FROM registros_uf"):
        record_id, digest, payload, *stored = row
        if (hashlib.sha256(payload.encode("utf-8")).digest() != digest
                or _fields(payload, uf, record_id) != tuple(stored)):
            raise SubsetError(f"Hash ou campos divergentes no registro {record_id}; recorte não publicado.")
        count += 1
        if count % 100000 == 0:
            _event(progress, "subset_rows_verified", verificados=count, registros=expected)
    if count != expected:
        raise SubsetError("Contagem do recorte inconsistente; arquivo parcial preservado.")


def export_uf(source, output, *, uf="DF", batch_ids=100000, cache_mib=256, progress=None):
    uf = uf.upper()
    if not re.fullmatch(r"[A-Z]{2}", uf):
        raise SubsetError("A UF deve conter duas letras, por exemplo DF.")
    if type(batch_ids) is not int or not 1 <= batch_ids <= 1000000:
        raise SubsetError("batch-ids precisa estar entre 1 e 1000000.")
    if type(cache_mib) is not int or not 16 <= cache_mib <= 4096:
        raise SubsetError("cache-mib precisa estar entre 16 e 4096.")
    source = Path(source).resolve(strict=True)
    _offline(source)
    output = Path(output).absolute()
    output = output.parent.resolve() / output.name
    if output == source or output.is_relative_to(source.parent):
        raise SubsetError("Escolha um destino fora da pasta do banco original, por exemplo $HOME/leitor-consultas/DF.sqlite.")
    pending = output.with_name("." + output.name + ".parcial")
    previous_umask = os.umask(0o077)
    try:
        output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with _lock(output.with_name(output.name + ".lock")):
            with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, isolation_level=None)) as original:
                original.execute("PRAGMA query_only=ON")
                original.execute("PRAGMA trusted_schema=OFF")
                original.execute(f"PRAGMA cache_size=-{cache_mib*1024}")
                original.execute("BEGIN")
                if original.execute("PRAGMA application_id").fetchone()[0] != SOURCE_ID:
                    raise SubsetError("A origem precisa ser um catálogo criado pelo consolidar_sqlite.py.")
                table = next((row for row in original.execute("PRAGMA table_list") if row[1] == "registros"), None)
                columns = {row[1]: row for row in original.execute("PRAGMA table_info(registros)")}
                if (not table or table[2] != "table" or table[4] or "id" not in columns
                        or columns["id"][5] != 1 or columns["id"][2].upper() != "INTEGER"):
                    raise SubsetError("A origem precisa usar a estrutura com id INTEGER PRIMARY KEY; o catálogo antigo requer reorganização antes.")
                if original.execute("SELECT count(*) FROM fontes WHERE completo=0").fetchone()[0]:
                    raise SubsetError("Ainda existem fontes incompletas na origem; conclua a carga antes do recorte.")
                signature = _signature(source)
                maximum = original.execute("SELECT coalesce(max(id),0) FROM registros").fetchone()[0]
                names = dict(original.execute("SELECT id,caminho FROM fontes"))
                expected = _json({"arquivo": hashlib.sha256(str(source).encode()).hexdigest(),
                                  "assinatura": signature, "maior_id": maximum, "uf": uf})
                if output.exists() and pending.exists():
                    raise SubsetError("Há arquivo final e parcial ao mesmo tempo; nenhum deles foi sobrescrito.")
                if output.exists():
                    _regular(output)
                    with closing(sqlite3.connect(output.as_uri() + "?mode=ro", uri=True)) as ready:
                        values = _validate_output(ready, expected)
                        if values.get("estado") != "concluido":
                            raise SubsetError("O arquivo final existente não está marcado como concluído.")
                        summary = {"database": str(output), "tabela": "registros_uf", "uf": uf,
                                   "registros": int(values["registros"]), "ja_concluido": True}
                        _event(progress, "complete", **summary)
                        return summary
                connection = _open_output(pending, expected, uf, maximum)
                try:
                    values = _meta(connection)
                    cursor_id, total, candidates = (int(values[key]) for key in ("ultimo_id", "registros", "candidatos"))
                    if not 0 <= cursor_id <= maximum:
                        raise SubsetError("Ponto de retomada inválido; parcial preservado.")
                    _event(progress, "subset_started", uf=uf, ultimo_id=cursor_id, maior_id=maximum,
                           registros=total, parcial=str(pending))
                    started = monotonic()
                    field_sql = ",".join('"' + name + '"' for name in FIELDS)
                    insert_sql = (f"INSERT INTO registros_uf(id,hash,fonte_id,tabela_origem,dados_original,{field_sql}) "
                                  "VALUES (" + ",".join("?" for _ in range(5+len(FIELDS))) + ")")
                    while cursor_id < maximum:
                        upper = min(maximum, cursor_id+batch_ids)
                        _event(progress, "scanning_ids", de=cursor_id+1, ate=upper, maior_id=maximum)
                        records, used, buffered = [], set(), 0
                        rows = original.execute('''SELECT id,hash,fonte_id,tabela_origem,dados FROM registros
                            WHERE id>? AND id<=? AND instr(dados,?)>0 ORDER BY id''', (cursor_id, upper, f"|{uf}|"))
                        with closing(rows):
                            for record_id, digest, origin_id, origin_table, payload in rows:
                                candidates += 1
                                encoded = payload.encode("utf-8")
                                if len(encoded) > MAX_ROW_BYTES:
                                    raise SubsetError(f"Registro {record_id} excede o limite de 4 MiB.")
                                fields = _fields(payload, uf, record_id)
                                if fields is None:
                                    continue
                                if origin_id not in names or hashlib.sha256(encoded).digest() != digest:
                                    raise SubsetError(f"Hash ou origem inválidos no registro {record_id}; parcial preservado.")
                                records.append((record_id, digest, origin_id, origin_table, payload, *fields))
                                used.add(origin_id)
                                buffered += len(encoded) + sum(len(value.encode("utf-8")) for value in fields)
                                if buffered >= 32*1024**2:
                                    upper = record_id
                                    break
                        _offline(source)
                        if _signature(source) != signature:
                            raise SubsetError("O banco original mudou; extração interrompida sem publicar o recorte.")
                        connection.execute("BEGIN IMMEDIATE")
                        try:
                            connection.executemany("INSERT OR IGNORE INTO fontes VALUES (?,?)", [(key, names[key]) for key in used])
                            connection.executemany(insert_sql, records)
                            total += len(records)
                            connection.executemany("UPDATE configuracao SET valor=? WHERE chave=?", [
                                (str(upper), "ultimo_id"), (str(total), "registros"), (str(candidates), "candidatos")])
                            connection.commit()
                        except BaseException:
                            connection.rollback()
                            raise
                        cursor_id = upper
                        _event(progress, "subset_committed", ultimo_id=cursor_id, maior_id=maximum,
                               percentual_ids=round(100*cursor_id/maximum, 2), registros=total,
                               segundos=round(monotonic()-started, 1))
                    original.rollback()
                    _event(progress, "building_subset_indexes", registros=total)
                    connection.execute("CREATE INDEX IF NOT EXISTS idx_registros_uf_cpf ON registros_uf(cpf)")
                    connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_registros_uf_hash ON registros_uf(hash)")
                    _verify(connection, uf, total, progress)
                    connection.execute("UPDATE configuracao SET valor='concluido' WHERE chave='estado'")
                finally:
                    connection.close()
                with pending.open("r+b") as stream:
                    os.fsync(stream.fileno())
                if output.exists() or output.is_symlink():
                    raise SubsetError("O destino apareceu durante a extração; arquivo parcial preservado.")
                pending.rename(output)
                if os.name == "posix":
                    descriptor = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(descriptor)
                    finally:
                        os.close(descriptor)
                summary = {"database": str(output), "tabela": "registros_uf", "uf": uf, "registros": total}
                _event(progress, "complete", **summary)
                return summary
    finally:
        os.umask(previous_umask)
