"""Append heterogeneous local records to one SQLite, then archive intact sources."""
from __future__ import annotations

from contextlib import ExitStack, closing, contextmanager
import codecs
import errno
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import struct
from time import monotonic
import unicodedata

from .acervo_types import AcervoReadError
from .contacts_import import _publish, _sync_directory
from .flatten_archives import _lock, _mkdir_durable, _real, _walk
from . import flat_archive_backend as archives
from . import mixed_encoding as _mixed_encoding  # Register the explicit mixed codec.


APPLICATION_ID = 0x4C444132
LOCK_NAME = ".importar-acervo.lock"
TEXT = {".txt", ".sql", ".md", ".html", ".htm", ".php", ".php2", ".save", ".scss", ".css",
        ".ts", ".js", ".svg", ".xml", ".pem", ".json", ".jsonl", ".ndjson", ".log"}
MAX_PAYLOAD = 32 * 1024**2


class AcervoImportError(ValueError):
    pass


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _signature(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.is_symlink()
            or getattr(path, "is_junction", lambda: False)()):
        raise AcervoImportError("Fonte ou destino deve ser arquivo regular, sem links.")
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def _same_moved(path, signature):
    actual = _signature(path)
    # FAT/exFAT may assign a different inode after a rename between directories.
    return [actual[0], actual[2], actual[3]] == [signature[0], signature[2], signature[3]]


def _key(name):
    return unicodedata.normalize("NFC", name).casefold()


def _kind(path):
    suffix = path.suffix.casefold()
    if suffix in (".csv", ".tsv"):
        return "csv"
    if suffix in TEXT:
        return "text"
    if suffix in (".db", ".sqlite", ".sqlite3"):
        return "sqlite"
    if suffix in (".xlsx", ".xls", ".dbf", ".mdb", ".accdb"):
        return "mdb" if suffix == ".accdb" else suffix[1:]
    if archives.recognized_archive(path):
        return "archive"
    return "binary"


@contextmanager
def _transaction(connection):
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
        connection.commit()
    except BaseException:
        try:
            connection.rollback()
        except sqlite3.Error:
            pass  # Preserve the original commit/read failure.
        raise


def _open_database(path, root, *, cache_mib, encoding, xml_backend="default"):
    exists = path.exists()
    if exists:
        _signature(path)
        # Read the stable application marker without asking SQLite to recover a
        # hot journal through a read-only connection. Only our marked database
        # may be opened writable and have its interrupted transaction recovered.
        with path.open("rb") as stream:
            header = stream.read(100)
        if (len(header) != 100 or header[:16] != b"SQLite format 3\0"
                or struct.unpack_from(">I", header, 68)[0] != APPLICATION_ID):
            raise AcervoImportError("O nome de saida pertence a outro banco; nada foi sobrescrito.")
    else:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(descriptor)
    connection = sqlite3.connect(path, isolation_level=None, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA trusted_schema=OFF")
        if not exists:
            connection.execute("PRAGMA page_size=32768")
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA synchronous=EXTRA")
        connection.execute(f"PRAGMA cache_size=-{cache_mib * 1024}")
        connection.execute("PRAGMA temp_store=FILE")
        connection.execute("PRAGMA mmap_size=0")
        if not exists:
            with _transaction(connection):
                connection.execute(f"PRAGMA application_id={APPLICATION_ID}")
                connection.execute("CREATE TABLE configuracao(chave TEXT PRIMARY KEY,valor TEXT NOT NULL)")
                connection.executemany("INSERT INTO configuracao VALUES(?,?)", (
                    ("formato", "1"), ("raiz", str(root)), ("encoding", encoding), ("geracao", "0"),
                    ("verificada", "-1"), ("estado", "importando"), ("xml_backend", xml_backend)))
                connection.execute("CREATE TABLE fontes(id INTEGER PRIMARY KEY,caminho TEXT NOT NULL UNIQUE,"
                                   "destino TEXT UNIQUE,assinatura TEXT NOT NULL,formato TEXT NOT NULL,"
                                   "estado TEXT NOT NULL,linhas INTEGER NOT NULL DEFAULT 0,checkpoint TEXT,erro TEXT)")
                connection.execute("CREATE TABLE registros(id INTEGER PRIMARY KEY,fonte_id INTEGER NOT NULL,"
                                   "ordem INTEGER NOT NULL,tabela_origem TEXT NOT NULL,tipo TEXT NOT NULL,"
                                   "dados TEXT,conteudo BLOB)")
                connection.execute("CREATE TABLE lotes(id INTEGER PRIMARY KEY,fonte_id INTEGER NOT NULL,"
                                   "primeiro_id INTEGER NOT NULL,ultimo_id INTEGER NOT NULL,linhas INTEGER NOT NULL,"
                                   "checkpoint TEXT NOT NULL)")
            _sync_directory(path.parent)
        settings = dict(connection.execute("SELECT chave,valor FROM configuracao"))
        if settings.get("limpeza_politica"):
            raise AcervoImportError("Esta e uma base limpa para consulta; nao retome a importacao nela.")
        if settings.get("formato") != "1" or settings.get("raiz") != str(root):
            raise AcervoImportError("Banco existente pertence a outra pasta ou versao.")
        if settings.get("encoding") != encoding:
            raise AcervoImportError("Retome com a mesma opcao de codificacao para preservar os checkpoints.")
        if settings.get("xml_backend", "default") != xml_backend:
            raise AcervoImportError("Retome com o mesmo backend XML; use outro arquivo de saida para iniciar um banco novo.")
        if connection.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger' LIMIT 1").fetchone():
            raise AcervoImportError("Banco de trabalho contem triggers inesperadas; fontes preservadas.")
        return connection
    except BaseException:
        connection.close()
        raise


class _Importer:
    def __init__(self, root, database, connection, *, encoding, xml_backend, batch_size, batch_mib, progress):
        self.root, self.database, self.connection = root, database, connection
        self.encoding, self.batch_size, self.batch_bytes = encoding, batch_size, batch_mib * 1024**2
        self.xml_backend = xml_backend
        self.progress = progress
        self.salvos = root / "SALVOS"
        self.failures, self.pending = [], []
        self.total_rows = connection.execute("SELECT coalesce(sum(linhas),0) FROM fontes").fetchone()[0]
        self.initial_rows = self.total_rows
        self.reserved = set()
        self.directories = {}
        self.started = monotonic()

    def event(self, stage, **values):
        if self.progress:
            self.progress({"stage": stage, **values})

    def relative(self, path):
        return path.relative_to(self.root).as_posix()

    def path(self, relative):
        if not isinstance(relative, str) or not relative or Path(relative).is_absolute() or ".." in Path(relative).parts:
            raise AcervoImportError("Caminho invalido no progresso do importador.")
        path = _real(self.root / relative)
        if not path.is_relative_to(self.root):
            raise AcervoImportError("Destino externo a pasta de dados foi recusado.")
        return path

    def inventory(self):
        reserved = {}
        for name in ("backup", "SALVOS"):
            matches = [path for path in self.root.iterdir() if _key(path.name) == _key(name)]
            if len(matches) > 1:
                raise AcervoImportError("Ha pastas reservadas com nomes equivalentes; nenhuma fonte sera movida.")
            reserved[name] = matches[0] if matches else self.root / name
            if reserved[name].exists():
                _real(reserved[name])
                if not reserved[name].is_dir():
                    raise AcervoImportError("backup e SALVOS precisam ser pastas, sem links.")
        self.salvos = reserved["SALVOS"]
        if self.salvos.exists():
            _real(self.salvos)
            if not self.salvos.is_dir() or self.salvos.stat().st_dev != self.root.stat().st_dev:
                raise AcervoImportError("SALVOS precisa ser uma pasta real no mesmo dispositivo.")
            self.reserved.update(_key(path.name) for path in self.salvos.iterdir())
        canonical = self.root / (self.root.name + ".sqlite")
        excluded = {self.database, canonical, self.root / LOCK_NAME, self.salvos, reserved["backup"]}
        # A separate output rebuilds from original files, never from the old
        # canonical database or its transaction/recovery files.
        for database in (self.database, canonical):
            excluded.update(Path(str(database) + ending) for ending in ("-journal", "-wal", "-shm"))
        self.reserved.update(_key(Path(row[0]).name) for row in self.connection.execute(
            "SELECT destino FROM fontes WHERE destino IS NOT NULL"))
        def walk_error(error):
            raise error
        # Snapshot only directory identities. No payloads are read by this walk;
        # empty original directories can then be removed without recursive delete.
        for current, directories, _ in os.walk(self.root, topdown=True, followlinks=False, onerror=walk_error):
            current = Path(current)
            directories[:] = [name for name in directories if current / name not in excluded]
            for name in directories:
                path = _real(current / name)
                info = path.lstat()
                if (not stat.S_ISDIR(info.st_mode) or os.path.ismount(path)
                        or info.st_dev != self.root.stat().st_dev):
                    raise AcervoImportError("Subpasta especial ou em outro dispositivo foi recusada.")
                if name in (".git", ".venv"):
                    raise AcervoImportError("Execute na pasta de dados, fora do repositorio e ambiente virtual.")
                self.directories[path] = (info.st_dev, info.st_ino)
        inventory = []
        for path in _walk(self.root, exclude=excluded, device=self.root.stat().st_dev):
            if path.name in (".git", ".venv") or any(part == ".git" for part in path.relative_to(self.root).parts):
                raise AcervoImportError("Execute na pasta de dados, fora do repositorio do projeto.")
            if path.name.endswith(("-journal", "-wal", "-shm")):
                parent = path.with_name(path.name.rsplit("-", 1)[0])
                if parent.is_file():
                    self.pending.append({"arquivo": self.relative(path), "reason": "sqlite_sidecar"})
                    continue
            kind = _kind(path)
            if kind == "archive":
                self.pending.append({"arquivo": self.relative(path), "reason": "archive_not_extracted"})
                continue
            inventory.append((path, kind, _signature(path)))
        self.event("discovered_sources", count=len(inventory), pending_archives=len(self.pending))
        return inventory

    def source(self, path, kind, signature):
        relative = self.relative(path)
        row = self.connection.execute("SELECT * FROM fontes WHERE caminho=?", (relative,)).fetchone()
        if row is None:
            with _transaction(self.connection):
                self.connection.execute("INSERT INTO fontes(caminho,assinatura,formato,estado) VALUES(?,?,?,'importando')",
                                        (relative, _json(signature), kind))
            return self.connection.execute("SELECT * FROM fontes WHERE caminho=?", (relative,)).fetchone()
        if row["estado"] in ("movido", "movendo"):
            if row["estado"] == "movido":
                raise AcervoImportError("Uma fonte ja guardada reapareceu na origem; nada foi reimportado.")
        if json.loads(row["assinatura"]) != signature or row["formato"] != kind:
            raise AcervoImportError("Fonte alterada desde o checkpoint; origem e lotes anteriores preservados.")
        return row

    def commit_batch(self, source, rows, checkpoint, *, complete=False):
        source_id, previous = source["id"], source["linhas"]
        if _signature(self.path(source["caminho"])) != json.loads(source["assinatura"]):
            raise AcervoReadError("A fonte mudou antes da confirmacao do lote; origem preservada.")
        encoded = _json(checkpoint)
        with _transaction(self.connection):
            if rows:
                first = self.connection.execute("SELECT coalesce(max(id),0)+1 FROM registros").fetchone()[0]
                self.connection.executemany(
                    "INSERT INTO registros(fonte_id,ordem,tabela_origem,tipo,dados,conteudo) VALUES(?,?,?,?,?,?)", rows)
                last = self.connection.execute("SELECT max(id) FROM registros").fetchone()[0]
                if last - first + 1 != len(rows):
                    raise AcervoImportError("IDs do lote divergiram; transacao cancelada.")
                self.connection.execute("INSERT INTO lotes(fonte_id,primeiro_id,ultimo_id,linhas,checkpoint) VALUES(?,?,?,?,?)",
                                        (source_id, first, last, len(rows), encoded))
            self.connection.execute("UPDATE fontes SET linhas=?,checkpoint=?,estado=?,erro=NULL WHERE id=?",
                                    (previous + len(rows), encoded, "carregado" if complete else "importando", source_id))
            self.connection.execute("UPDATE configuracao SET valor=cast(valor AS INTEGER)+1 WHERE chave='geracao'")
            self.connection.execute("UPDATE configuracao SET valor='importando' WHERE chave='estado'")
        source["linhas"] += len(rows)
        source["checkpoint"] = encoded
        self.total_rows += len(rows)
        self.event("rows_committed", source_id=source_id, arquivo=source["caminho"], linhas=source["linhas"],
                   total_rows=self.total_rows, batch_rows=len(rows),
                   linhas_por_segundo=round((self.total_rows - self.initial_rows) / max(0.001, monotonic() - self.started), 1))

    def load(self, path, kind, signature):
        from .acervo_readers import read_source
        source = dict(self.source(path, kind, signature))
        if source["estado"] in ("carregado", "movendo"):
            self.event("source_already_loaded", arquivo=source["caminho"], rows=source["linhas"])
            return
        self.event("importing_source", arquivo=source["caminho"], formato=kind, rows=source["linhas"])
        checkpoint = json.loads(source["checkpoint"]) if source["checkpoint"] else None
        rows, size = [], 0
        complete = False
        deferred = kind in ("csv", "text")
        requested = False
        options = {"checkpoint_requested": lambda: requested} if deferred else {}
        if kind in ("xls", "xlsx"):
            from .acervo_isolation import isolated_source
            backend_options = {"xml_backend": self.xml_backend} if kind == "xlsx" and self.xml_backend != "default" else {}
            source_reader = isolated_source(path, kind=kind, encoding=self.encoding, checkpoint=checkpoint,
                                            **backend_options)
        else:
            source_reader = read_source(path, kind=kind, encoding=self.encoding, checkpoint=checkpoint, **options)
        with closing(source_reader) as reader:
            for record in reader:
                checkpoint = record.checkpoint
                if record.tipo == "checkpoint":
                    if not deferred or not requested or not rows:
                        raise AcervoReadError("Controle de checkpoint inesperado; fonte preservada.")
                    self.commit_batch(source, rows, checkpoint)
                    rows, size, requested = [], 0, False
                    continue
                if record.tipo == "controle":
                    if checkpoint.get("done"):
                        complete = True
                    continue
                data = None if record.dados is None else _json(record.dados)
                payload_bytes = (len(data.encode("utf-8")) if data is not None else 0) + len(record.conteudo or b"")
                if payload_bytes > MAX_PAYLOAD:
                    raise AcervoReadError("Registro convertido excede 32 MiB; fonte preservada.")
                if not deferred and rows and size + payload_bytes > self.batch_bytes:
                    # Commit the previous cookie, never a record not yet inserted.
                    self.commit_batch(source, rows, previous_checkpoint)
                    rows, size = [], 0
                rows.append((source["id"], source["linhas"] + len(rows) + 1,
                             record.tabela, record.tipo, data, record.conteudo))
                size += payload_bytes
                previous_checkpoint = checkpoint
                if len(rows) >= self.batch_size or size >= self.batch_bytes:
                    if deferred:
                        requested = True
                    else:
                        self.commit_batch(source, rows, checkpoint)
                        rows, size = [], 0
        if not complete or _signature(path) != signature:
            raise AcervoReadError("Leitura incompleta ou fonte alterada; arquivo preservado.")
        self.commit_batch(source, rows, checkpoint, complete=True)
        self.event("source_loaded", arquivo=source["caminho"], rows=source["linhas"])

    def verify(self):
        settings = dict(self.connection.execute("SELECT chave,valor FROM configuracao"))
        if settings["geracao"] == settings["verificada"]:
            self.event("database_already_verified", rows=self.total_rows)
            return
        self.event("verifying_database", rows=self.total_rows, check="quick_check")
        messages = []
        result_count = 0
        only_ok = True
        try:
            # One finding already blocks publication. Limiting errors also keeps
            # SQLite from losing an initial finding when a later page is unreadable.
            for row in self.connection.execute("PRAGMA quick_check(1)"):
                result_count += 1
                if row[0] != "ok":
                    only_ok = False
                    if len(messages) < 100:
                        messages.append(str(row[0])[:4096])
        except sqlite3.Error as error:
            from .sqlite_errors import sqlite_error_details
            raise self.integrity_failure(messages, sqlite_error_details(error)) from error
        if result_count != 1 or not only_ok:
            raise self.integrity_failure(messages)
        maximum = self.connection.execute("SELECT coalesce(max(id),0) FROM registros").fetchone()[0]
        counts = self.connection.execute("SELECT coalesce(sum(linhas),0),coalesce(max(ultimo_id),0),"
                                         "coalesce(sum(ultimo_id-primeiro_id+1),0) FROM lotes").fetchone()
        if tuple(counts) != (self.total_rows, maximum, self.total_rows) or maximum != self.total_rows:
            raise AcervoImportError("Contadores e intervalos dos lotes divergiram; fontes preservadas.")
        by_source = dict(self.connection.execute("SELECT fonte_id,sum(linhas) FROM lotes GROUP BY fonte_id"))
        if any(by_source.get(row[0], 0) != row[1] for row in self.connection.execute("SELECT id,linhas FROM fontes")):
            raise AcervoImportError("Contagem por fonte divergente; arquivos preservados.")
        with _transaction(self.connection):
            self.connection.execute("UPDATE configuracao SET valor=? WHERE chave='verificada'", (settings["geracao"],))
        self.event("database_verified", rows=self.total_rows)

    def integrity_failure(self, messages, sqlite_details=None):
        from .acervo_diagnostics import persist_report
        report = {"check": "quick_check", "status": "failed", "database": str(self.database),
                  "sqlite_version": sqlite3.sqlite_version, "messages": messages,
                  "sqlite_error": sqlite_details, "rows_confirmed": self.total_rows}
        details = {"check": "quick_check", "errors": messages}
        if sqlite_details:
            details.update(sqlite_details)
        try:
            details["report"] = str(persist_report(self.database, report))
        except (OSError, ValueError) as error:
            # Disk/log failures must never hide the original integrity findings.
            details["report_error"] = archives._exception_details(error)
        self.event("database_integrity_failed", **details)
        failure = AcervoImportError("Conferencia de integridade falhou; nenhuma fonte sera movida.")
        failure.details = details
        return failure

    def destination(self, source):
        if source["destino"]:
            target = self.path(source["destino"])
            if target.parent != self.salvos:
                raise AcervoImportError("Destino do progresso nao esta dentro de SALVOS.")
            return target
        name = Path(source["caminho"]).name
        candidate = name
        counter = 0
        while _key(candidate) in self.reserved:
            counter += 1
            suffix = hashlib.sha256((source["caminho"] + str(counter)).encode("utf-8")).hexdigest()[:16]
            stem, extension = os.path.splitext(name)
            budget = max(1, 240 - 18 - len(extension.encode("utf-8")))
            stem = stem.encode("utf-8")[:budget].decode("utf-8", errors="ignore") or "arquivo"
            candidate = stem + "__" + suffix + extension
        self.reserved.add(_key(candidate))
        target = self.salvos / candidate
        with _transaction(self.connection):
            self.connection.execute("UPDATE fontes SET destino=?,estado='movendo' WHERE id=?",
                                    (self.relative(target), source["id"]))
        return target

    def move(self, source):
        original = self.path(source["caminho"])
        signature = json.loads(source["assinatura"])
        target = self.destination(source)
        self.event("before_source_move", arquivo=source["caminho"], destino=self.relative(target))
        if original.exists():
            if target.exists() or _signature(original) != signature:
                raise AcervoImportError("Origem alterada ou destino ocupado; nenhum arquivo foi sobrescrito.")
            _publish(original, target)
            try:
                self.event("source_renamed", arquivo=source["caminho"], destino=self.relative(target))
            finally:
                _sync_directory(target.parent)
                _sync_directory(original.parent)
        else:
            if not target.exists() or not _same_moved(target, signature):
                raise AcervoImportError("Fonte ausente sem destino confirmado; preserve o banco e SALVOS.")
            _sync_directory(target.parent)
            if original.parent.exists():
                _sync_directory(original.parent)
        if not _same_moved(target, signature):
            raise AcervoImportError("O arquivo guardado mudou; estado preservado para diagnostico.")
        with _transaction(self.connection):
            self.connection.execute("UPDATE fontes SET estado='movido',erro=NULL WHERE id=?", (source["id"],))
        self.event("source_moved", arquivo=source["caminho"], destino=self.relative(target))

    def failure(self, path, error):
        details = getattr(error, "details", None) or archives._exception_details(error)
        message = str(error) if isinstance(error, (AcervoImportError, AcervoReadError)) else "Falha ao ler ou mover a fonte."
        entry = {"arquivo": path, "error": message, "details": details}
        self.failures.append(entry)
        with _transaction(self.connection):
            self.connection.execute("UPDATE fontes SET erro=? WHERE caminho=?", (_json(entry), path))
        self.event("source_failed", **entry)

    def empty_directories(self):
        for path, identity in sorted(self.directories.items(), key=lambda item: len(item[0].parts), reverse=True):
            if not path.exists():
                continue
            _real(path)
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != identity:
                raise AcervoImportError("Uma pasta original foi substituida; limpeza interrompida.")
            try:
                path.rmdir()
            except OSError as error:
                if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                    raise
            else:
                _sync_directory(path.parent)

    def run(self, *, move_sources):
        inventory = self.inventory()
        seen = {self.relative(path) for path, _, _ in inventory}
        for source in self.connection.execute("SELECT * FROM fontes WHERE estado!='movido'").fetchall():
            if source["caminho"] not in seen and source["estado"] != "movendo":
                self.failure(source["caminho"], AcervoImportError("Uma fonte ainda nao guardada esta ausente."))
        for path, kind, signature in inventory:
            try:
                self.load(path, kind, signature)
            except (AcervoReadError, AcervoImportError, OSError, ValueError) as error:
                self.failure(self.relative(path), error)
        self.verify()
        if move_sources:
            _mkdir_durable(self.salvos)
            states = {_key(row["caminho"]): row["estado"] for row in self.connection.execute("SELECT caminho,estado FROM fontes")}
            for source in self.connection.execute("SELECT * FROM fontes WHERE estado IN ('carregado','movendo')").fetchall():
                original = Path(source["caminho"])
                if original.suffix.casefold() in (".dbt", ".fpt"):
                    related = states.get(_key(original.with_suffix(".dbf").as_posix()))
                    if related is not None and related not in ("carregado", "movendo", "movido"):
                        self.event("source_deferred", arquivo=source["caminho"], reason="dbf_not_complete")
                        continue
                try:
                    self.move(source)
                except (AcervoImportError, OSError, ValueError) as error:
                    self.failure(source["caminho"], error)
            self.empty_directories()
        report = {"stage": "partial" if self.failures or self.pending else "complete",
                  "status": "partial" if self.failures or self.pending else "complete",
                  "database": str(self.database), "rows": self.total_rows,
                  "files_moved": self.connection.execute("SELECT count(*) FROM fontes WHERE estado='movido'").fetchone()[0],
                  "files_loaded": self.connection.execute("SELECT count(*) FROM fontes WHERE estado IN ('carregado','movendo','movido')").fetchone()[0],
                  "failures": self.failures, "pending_archives": self.pending}
        with _transaction(self.connection):
            self.connection.execute("UPDATE configuracao SET valor=? WHERE chave='estado'", (report["status"],))
            self.connection.execute("INSERT INTO configuracao VALUES('relatorio',?) ON CONFLICT(chave) DO UPDATE SET valor=excluded.valor",
                                    (_json(report),))
        self.event(report["stage"], **{key: value for key, value in report.items() if key != "stage"})
        return report


def import_archive(folder, *, database=None, batch_size=50000, batch_mib=64, cache_mib=1024,
                   encoding="auto", xml_backend="default", progress=None, move_sources=True):
    if type(batch_size) is not int or not 1 <= batch_size <= 1_000_000:
        raise AcervoImportError("batch-size precisa estar entre 1 e 1000000.")
    if type(batch_mib) is not int or not 4 <= batch_mib <= 1024:
        raise AcervoImportError("batch-mib precisa estar entre 4 e 1024.")
    if type(cache_mib) is not int or not 16 <= cache_mib <= 16384:
        raise AcervoImportError("cache-mib precisa estar entre 16 e 16384.")
    if not isinstance(encoding, str) or not encoding or type(move_sources) is not bool:
        raise AcervoImportError("Opcoes de codificacao ou movimentacao invalidas.")
    if xml_backend not in ("default", "python"):
        raise AcervoImportError("Backend XML invalido; escolha default ou python.")
    if encoding != "auto":
        try:
            codecs.lookup(encoding)
        except LookupError:
            raise AcervoImportError("Codificacao desconhecida; nenhum banco foi criado.") from None
    root = _real(folder)
    if (not root.is_dir() or root == Path(root.anchor) or root == Path.home().resolve()
            or (root / ".git").exists() or root.name.casefold() in ("backup", "salvos")):
        raise AcervoImportError("Escolha uma pasta de dados real, fora da raiz, home e repositorio.")
    canonical = root / (root.name + ".sqlite")
    database = canonical if database is None else _real(database)
    if database != canonical and database.is_relative_to(root):
        raise AcervoImportError("A saida alternativa precisa ficar fora da pasta dos dados e suas subpastas.")
    if not _real(database.parent).is_dir():
        raise AcervoImportError("Crie primeiro a pasta externa que recebera o banco; nenhuma fonte foi alterada.")
    with ExitStack() as locks:
        locks.enter_context(_lock(root / LOCK_NAME))
        if database != canonical:
            locks.enter_context(_lock(database.parent / LOCK_NAME))
        with closing(_open_database(database, root, cache_mib=cache_mib, encoding=encoding,
                                     xml_backend=xml_backend)) as connection:
            importer = _Importer(root, database, connection, encoding=encoding, xml_backend=xml_backend, batch_size=batch_size,
                                 batch_mib=batch_mib, progress=progress)
            importer.event("import_settings", batch_size=batch_size, batch_mib=batch_mib, cache_mib=cache_mib,
                           journal_mode="DELETE", synchronous="EXTRA", page_size=connection.execute("PRAGMA page_size").fetchone()[0],
                           deduplicate=False, database=str(database), xml_backend=xml_backend)
            return importer.run(move_sources=move_sources)
