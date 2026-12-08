"""Recursively extract archives and move intact regular files into one flat root."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import uuid

from . import flat_archive_backend as backend
from .contacts_import import ContactImportError, _cleanup_all, _publish, _sync_directory


APPLICATION_ID = 0x4C444641


class FlattenError(ValueError):
    pass


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _signature(path):
    value = path.lstat()
    if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1 or path.is_symlink():
        raise FlattenError("Arquivo especial ou link encontrado; nenhum conteúdo será descartado.")
    return [value.st_size, value.st_mtime_ns]


def _real(path):
    path = Path(path).absolute()
    if path != path.resolve() or path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        raise FlattenError("Use uma pasta real, sem links, junções ou componentes '..'.")
    return path


def _mkdir_durable(path):
    """Persist new parent entries before any original is moved below them."""
    missing, current = [], path
    while not current.exists():
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir()
        _sync_directory(directory)
        _sync_directory(directory.parent)
    if not path.is_dir():
        raise FlattenError("Uma pasta de destino foi substituída por outro tipo de arquivo.")


def _walk(area, *, exclude=(), device=None):
    """Fail closed on any unhandled entry; never silently omit a subtree."""
    excluded = set(exclude)
    def failed(error):
        raise error
    for current, directories, files in os.walk(area, topdown=True, followlinks=False, onerror=failed):
        current = Path(current)
        retained = []
        for name in sorted(directories):
            path = current / name
            if path in excluded:
                continue
            info = path.lstat()
            if (path.is_symlink() or getattr(path, "is_junction", lambda: False)()
                    or not stat.S_ISDIR(info.st_mode) or os.path.ismount(path)
                    or device is not None and info.st_dev != device):
                raise FlattenError("Subpasta contém link, ponto de montagem ou tipo especial; árvore preservada.")
            retained.append(name)
        directories[:] = retained
        for name in sorted(files):
            path = current / name
            if path in excluded:
                continue
            _signature(path)
            if device is not None and path.stat().st_dev != device:
                raise FlattenError("Um arquivo está em outro dispositivo; árvore preservada.")
            yield path


@contextmanager
def _lock(path):
    if path.is_symlink():
        raise FlattenError("Reserva de execução inválida.")
    with path.open("a+b") as stream:
        stream.seek(0, os.SEEK_END)
        if not stream.tell():
            stream.write(b"0")
            stream.flush()
        try:
            if os.name == "nt":
                import msvcrt
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise FlattenError("Outra extração já está em execução nesta pasta.") from None
        try:
            yield
        finally:
            if os.name == "nt":
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


class _Organizer:
    def __init__(self, root, backup, workspace, connection, max_depth, progress, batch_files=128):
        self.root, self.backup, self.workspace, self.connection = root, backup, workspace, connection
        self.max_depth, self.progress = max_depth, progress
        self.device = root.stat().st_dev
        self.failures = []
        self.attempted = set()
        self.batch_files = batch_files
        self._reserved_names = None

    def event(self, stage, **values):
        if self.progress is not None:
            self.progress({"stage": stage, **values})

    def relative(self, path):
        return path.relative_to(self.root).as_posix()

    def path(self, relative):
        if not isinstance(relative, str):
            raise FlattenError("Caminho inválido no registro de progresso.")
        part = Path(relative)
        if part.is_absolute() or ".." in part.parts or not part.parts:
            raise FlattenError("Caminho externo no registro de progresso.")
        target = _real(self.root / part)
        if not target.is_relative_to(self.root):
            raise FlattenError("Movimentação fora da pasta escolhida foi recusada.")
        return target

    def failure(self, archive, error):
        failure = {"archive": str(archive), "error": str(error)}
        details = backend._exception_details(error)
        if details:
            failure["details"] = details
        self.failures.append(failure)
        self.event("archive_failed", **failure)

    def inspection_log(self, group):
        identity = hashlib.sha256(self.relative(group.archive).encode("utf-8")).hexdigest()[:32]
        return self.workspace / "logs" / (identity + ".listing.log")

    def _apply_move(self, row, dirty_directories):
        token, source_rel, destination_rel, encoded, kind, done = row
        source, destination = self.path(source_rel), self.path(destination_rel)
        signature = json.loads(encoded)
        if done:
            return destination
        if destination.exists():
            if source.exists() or _signature(destination) != signature:
                raise FlattenError("Destino já ocupado ou alterado; nada foi sobrescrito. Confira o relatório.")
            dirty_directories.add(destination.parent)
            if source.parent.exists():
                dirty_directories.add(source.parent)
        else:
            if not source.exists() or _signature(source) != signature:
                raise FlattenError("Um arquivo planejado desapareceu ou mudou; movimentação interrompida.")
            _mkdir_durable(destination.parent)
            _real(destination.parent)
            _publish(source, destination)
            dirty_directories.update((destination.parent, source.parent))
            # The destination reservation was committed before rename. A crash
            # at this callback is reconciled without creating another copy.
            self.event("file_published" if kind == "publish" else "volume_moved",
                       source=source_rel, destination=destination_rel)
        return destination

    def _commit_moves(self, rows, *, kind):
        pending = [row for row in rows if not row[5]]
        if not pending:
            return
        directories = set()
        failure = None
        try:
            self.event("move_batch_planned", files=len(pending), kind=kind)
            for row in pending:
                self._apply_move(row, directories)
        except BaseException as error:
            failure = error
            raise
        finally:
            # Sync every changed directory once, including after interruption.
            # The durable reservations stay pending until all names are synced.
            _cleanup_all((lambda directory=directory: _sync_directory(directory)
                          for directory in sorted(directories, key=str)), failure)
        with self.connection:
            self.connection.executemany("UPDATE moves SET done=1 WHERE token=?", ((row[0],) for row in pending))
        self.event("move_batch_committed", files=len(pending), kind=kind)

    def replay_moves(self):
        last = 0
        while True:
            saved = self.connection.execute(
                "SELECT rowid,token,source,destination,signature,kind,done FROM moves "
                "WHERE done=0 AND rowid>? ORDER BY rowid LIMIT ?", (last, self.batch_files)).fetchall()
            if not saved:
                return
            self._commit_moves([row[1:] for row in saved], kind="resume")
            last = saved[-1][0]

    def move(self, source, destination, kind):
        self.move_many(((source, destination),), kind=kind)
        return destination

    def _prepare_move(self, source, destination, kind):
        source_rel, destination_rel = self.relative(source), self.relative(destination)
        existing = self.connection.execute(
            "SELECT token,source,destination,signature,kind,done FROM moves WHERE source=?", (source_rel,)).fetchone()
        if existing is not None:
            if existing[2] != destination_rel:
                raise FlattenError("O destino difere do planejamento anterior; arquivos preservados.")
            return existing, False
        signature = _signature(source)
        token = hashlib.sha256((source_rel + "\0" + _json(signature) + "\0" + kind).encode()).hexdigest()
        return (token, source_rel, destination_rel, _json(signature), kind, 0), True

    def _reserve_and_move(self, prepared, *, kind):
        with self.connection:
            self.connection.executemany("INSERT INTO moves VALUES(?,?,?,?,?,?)",
                                        (row for row, fresh in prepared if fresh))
        self._commit_moves([row for row, _ in prepared], kind=kind)

    def move_many(self, items, *, kind):
        prepared = []
        for source, destination in items:
            prepared.append(self._prepare_move(source, destination, kind))
            if len(prepared) >= self.batch_files:
                self._reserve_and_move(prepared, kind=kind)
                prepared.clear()
        if prepared:
            self._reserve_and_move(prepared, kind=kind)

    def _names(self):
        if self._reserved_names is None:
            self._reserved_names = {path.name.casefold() for path in self.root.iterdir()}
            self._reserved_names.update(Path(row[0]).name.casefold() for row in self.connection.execute(
                "SELECT destination FROM moves WHERE kind='publish'"))
        return self._reserved_names

    def _publication_destination(self, source):
        source_rel = self.relative(source)
        planned = self.connection.execute("SELECT destination FROM moves WHERE source=?", (source_rel,)).fetchone()
        if planned is not None:
            return self.path(planned[0]), None
        occupied = self._names()
        name = source.name
        if name.casefold() in occupied:
            suffix = Path(name).suffix
            stem = name[:-len(suffix)] if suffix else name
            digest = hashlib.sha256(source_rel.encode("utf-8")).hexdigest()
            for length in (12, 20, 32, 64):
                # Keep long names below usual NAME_MAX even with multibyte text.
                allowed = max(1, 230 - len(suffix.encode("utf-8")) - length)
                short = stem
                while len(short.encode("utf-8")) > allowed:
                    short = short[:-1]
                candidate = f"{short}__{digest[:length]}{suffix}"
                if candidate.casefold() not in occupied:
                    name = candidate
                    break
            else:
                raise FlattenError("Não foi possível reservar um nome único; arquivo preservado.")
        occupied.add(name.casefold())
        return self.root / name, name.casefold()

    def publish_many(self, sources):
        prepared, reserved = [], set()
        try:
            for source in sources:
                destination, name = self._publication_destination(source)
                if name is not None:
                    reserved.add(name)
                prepared.append(self._prepare_move(source, destination, "publish"))
                if len(prepared) >= self.batch_files:
                    # Reservations become persistent before the first rename.
                    with self.connection:
                        self.connection.executemany("INSERT INTO moves VALUES(?,?,?,?,?,?)",
                                                    (row for row, fresh in prepared if fresh))
                    reserved.clear()
                    self._commit_moves([row for row, _ in prepared], kind="publish")
                    prepared.clear()
            if prepared:
                with self.connection:
                    self.connection.executemany("INSERT INTO moves VALUES(?,?,?,?,?,?)",
                                                (row for row, fresh in prepared if fresh))
                reserved.clear()
                self._commit_moves([row for row, _ in prepared], kind="publish")
        finally:
            if reserved:
                self._names().difference_update(reserved)

    def publish(self, source):
        self.publish_many((source,))

    def empty_directories(self, area, *, exclude=()):
        excluded = set(exclude)
        candidates = []
        for current, directories, _ in os.walk(area, topdown=True, followlinks=False):
            current = Path(current)
            directories[:] = [name for name in directories if current / name not in excluded]
            for name in directories:
                path = _real(current / name)
                if path.is_symlink() or os.path.ismount(path):
                    raise FlattenError("Uma subpasta mudou durante a limpeza; preservada.")
                candidates.append(path)
        for path in sorted(candidates, key=lambda value: len(value.parts), reverse=True):
            try:
                path.rmdir()  # Never recursive deletion; nonempty trees survive.
            except OSError as error:
                if path.exists() and any(path.iterdir()):
                    continue
                raise error

    def _validate_stage(self, job):
        stage = self.path(job["stage"])
        outputs = job["outputs"]
        actual = {self.relative(path): path for path in _walk(stage, device=self.device)}
        for relative, signature in outputs.items():
            if relative in actual:
                if _signature(actual.pop(relative)) != signature:
                    raise FlattenError("Um arquivo extraído foi alterado; área de trabalho preservada.")
            else:
                moved = self.connection.execute("SELECT destination,signature FROM moves WHERE source=?", (relative,)).fetchone()
                if moved is None or json.loads(moved[1]) != signature or _signature(self.path(moved[0])) != signature:
                    raise FlattenError("Arquivo extraído ausente sem movimentação confirmada; confira o progresso.")
        if actual:
            raise FlattenError("A área de extração contém arquivos que não constam no progresso.")

    def _save_job(self, job):
        with self.connection:
            self.connection.execute("INSERT INTO jobs VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET state=excluded.state,data=excluded.data",
                                    (job["id"], job["state"], _json(job)))

    def _validate_volumes(self, job):
        for relative, signature in job["volumes"].items():
            source = self.path(relative)
            if source.exists():
                if _signature(source) != signature:
                    raise FlattenError("O compactado mudou após a extração; saídas e origem preservadas.")
                continue
            moved = self.connection.execute(
                "SELECT destination,signature FROM moves WHERE source=? AND kind='backup'", (relative,)).fetchone()
            if (moved is None or json.loads(moved[1]) != signature
                    or not self.path(moved[0]).exists() or _signature(self.path(moved[0])) != signature):
                raise FlattenError("Volume ausente sem backup confirmado; saídas preservadas.")

    def archive(self, group, *, depth):
        if depth > self.max_depth:
            raise FlattenError("Limite de extrações aninhadas atingido; arquivos preservados.")
        manifest = backend.inspect_set(group, log_path=self.inspection_log(group))
        volumes = list(manifest.volumes)
        signatures = {self.relative(path): _signature(path) for path in volumes}
        identity = {"archive": self.relative(manifest.archive), "volumes": signatures}
        job_id = hashlib.sha256(_json(identity).encode()).hexdigest()[:32]
        saved = self.connection.execute("SELECT data FROM jobs WHERE id=?", (job_id,)).fetchone()
        if saved is not None:
            job = json.loads(saved[0])
            if job["state"] == "done":
                raise FlattenError("Um compactado já processado reapareceu; preserve-o e confira o relatório.")
        else:
            job = {"id": job_id, "state": "planned", "archive": identity["archive"],
                   "volumes": signatures, "kind": group.kind, "depth": depth,
                   "stage": self.relative(self.workspace / "pendentes" / job_id), "outputs": {}}
            self._save_job(job)
        self.process_job(job, manifest=manifest)

    def process_job(self, job, *, manifest=None):
        if job["id"] in self.attempted:
            return False
        self.attempted.add(job["id"])
        if job["state"] in ("done", "superseded"):
            return True
        stage = self.path(job["stage"])
        if job["state"] != "extracted":
            if any(not self.path(path).exists() or _signature(self.path(path)) != signature
                   for path, signature in job["volumes"].items()):
                job["state"] = "superseded"
                self._save_job(job)
                self.event("source_changed_before_extraction", archive=job["archive"])
                return False
            group = backend.ArchiveSet(self.path(job["archive"]), job["kind"],
                                       tuple(self.path(value) for value in job["volumes"]))
            manifest = manifest or backend.inspect_set(group, log_path=self.inspection_log(group))
            if set(self.relative(path) for path in manifest.volumes) != set(job["volumes"]):
                raise FlattenError("As partes do conjunto mudaram; arquivos preservados.")
            if stage.exists():
                attempts = self.workspace / "tentativas"
                _mkdir_durable(attempts)
                _publish(stage, attempts / (job["id"] + "-" + uuid.uuid4().hex[:12]))
                _sync_directory(attempts)
            _mkdir_durable(stage)
            job["state"] = "extracting"
            self._save_job(job)
            log = self.workspace / "logs" / (job["id"] + ".log")
            self.event("extracting_archive", archive=job["archive"], log=self.relative(log),
                       depth=job["depth"], backend=manifest.backend)
            backend.extract_set(manifest, stage, log)
            if any(_signature(self.path(path)) != signature for path, signature in job["volumes"].items()):
                raise FlattenError("O compactado mudou durante a extração; saídas preservadas.")
            job["outputs"] = {self.relative(path): _signature(path) for path in _walk(stage, device=self.device)}
            job["state"] = "extracted"
            self._save_job(job)
            self.event("archive_extracted", archive=job["archive"], job_id=job["id"])
        self._validate_volumes(job)
        self._validate_stage(job)
        before = len(self.failures)
        self.process_area(stage, depth=job["depth"] + 1)
        if len(self.failures) != before:
            return False
        self._validate_volumes(job)
        self._validate_stage(job)
        def regular_outputs():
            for path in _walk(stage, device=self.device):
                if backend.recognized_archive(path):
                    raise FlattenError("Um compactado não foi resolvido; original preservado.")
                yield path
        self.publish_many(regular_outputs())
        self.empty_directories(stage)
        if any(stage.iterdir()):
            raise FlattenError("A área extraída ainda contém itens pendentes; compactados preservados.")
        self._validate_volumes(job)
        self.move_many(((self.path(relative), self.workspace / "compactados" / job["id"] / Path(relative).name)
                        for relative in job["volumes"]), kind="backup")
        job["state"] = "done"
        self._save_job(job)
        stage.rmdir()
        self.event("archive_backed_up", archive=job["archive"], volumes=len(job["volumes"]), job_id=job["id"])
        return True

    def process_area(self, area, *, depth, skip_archives=()):
        exclude = (self.backup,) if area == self.root else ()
        for group in backend.discover_sets(area, exclude_paths=exclude):
            if self.relative(group.archive) in skip_archives:
                continue
            try:
                self.archive(group, depth=depth)
            except (backend.ArchiveBackendError, FlattenError, OSError, ContactImportError) as error:
                self.failure(self.relative(group.archive), error)

    def run(self):
        saved = self.connection.execute("SELECT data FROM jobs WHERE state NOT IN ('done','superseded') ORDER BY rowid DESC").fetchall()
        jobs = [json.loads(row[0]) for row in saved]
        # Pending renames may refer to staged records. Check their original
        # archive and the staging tree before replay can publish another file.
        for job in jobs:
            if job["state"] == "extracted":
                try:
                    self._validate_volumes(job)
                    self._validate_stage(job)
                except (backend.ArchiveBackendError, FlattenError, OSError, ContactImportError) as error:
                    self.failure(job["archive"], error)
        if not self.failures:
            self.replay_moves()
            for job in jobs:
                try:
                    self.process_job(job)
                except (backend.ArchiveBackendError, FlattenError, OSError, ContactImportError) as error:
                    self.failure(job["archive"], error)
            # A failed archive must not block independent newly discovered sets.
            # The global gate above still protects an invalid extracted checkpoint
            # before any pending move can be replayed. Do not retry a failed job
            # twice during this run; changed sources marked superseded may be new.
            attempted_archives = {job["archive"] for job in jobs
                                  if job["id"] in self.attempted and job["state"] != "superseded"}
            self.process_area(self.root, depth=1, skip_archives=attempted_archives)
        if not self.failures:
            def originals():
                for path in _walk(self.root, exclude=(self.backup,), device=self.device):
                    if path.parent == self.root:
                        continue
                    if backend.recognized_archive(path):
                        raise FlattenError("Compactado pendente encontrado; pastas preservadas.")
                    yield path
            self.publish_many(originals())
            self.empty_directories(self.root, exclude=(self.backup,))
        directories = [path.name for path in self.root.iterdir() if path.is_dir() and path != self.backup]
        if directories and not self.failures:
            raise FlattenError("Ainda existem subpastas na origem; confira o relatório antes de continuar.")
        report = {"status": "partial" if self.failures else "complete", "folder": str(self.root),
                  "backup": str(self.backup), "failures": self.failures,
                  "extracted_sets": self.connection.execute("SELECT count(*) FROM jobs WHERE state='done'").fetchone()[0],
                  "published_files": self.connection.execute("SELECT count(*) FROM moves WHERE kind='publish' AND done=1").fetchone()[0],
                  "backed_up_volumes": self.connection.execute("SELECT count(*) FROM moves WHERE kind='backup' AND done=1").fetchone()[0],
                  "remaining_directories": directories, "updated_at": datetime.now(timezone.utc).isoformat()}
        temporary = self.workspace / (".report-" + uuid.uuid4().hex + ".json")
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.workspace / "relatorio.json")
        _sync_directory(self.workspace)
        self.event(report["status"], **report)
        return report


def organize_folder(folder, *, max_depth=32, batch_files=128, progress=None):
    if type(max_depth) is not int or not 1 <= max_depth <= 100:
        raise FlattenError("max-depth precisa estar entre 1 e 100.")
    if type(batch_files) is not int or not 1 <= batch_files <= 4096:
        raise FlattenError("batch-files precisa estar entre 1 e 4096.")
    if progress is not None and not callable(progress):
        raise FlattenError("Callback de progresso inválido.")
    root = _real(folder)
    forbidden = {Path(root.anchor), Path.home().resolve(), Path(__file__).resolve().parents[1]}
    if not root.is_dir() or root in forbidden or os.path.ismount(root) or root.name.casefold() == "backup":
        raise FlattenError("Escolha uma subpasta dos dados; não use a raiz do disco, home, projeto ou backup.")
    matches = [path for path in root.iterdir() if path.name.casefold() == "backup"]
    if len(matches) > 1:
        raise FlattenError("Há pastas backup com nomes equivalentes; confira antes de prosseguir.")
    backup = _real(matches[0] if matches else root / "backup")
    if backup.exists() and (not backup.is_dir() or backup.stat().st_dev != root.stat().st_dev or os.path.ismount(backup)):
        raise FlattenError("backup precisa ser uma pasta real no mesmo disco.")
    # Inspect the entire original tree before moving even the first file.
    for _ in _walk(root, exclude=(backup,), device=root.stat().st_dev):
        pass
    workspace = _real(backup / "extrair-achatar")
    journal = _real(workspace / "estado.sqlite")
    if workspace.exists() and not journal.exists() and any(workspace.iterdir()):
        raise FlattenError("A pasta de trabalho já contém arquivos alheios; nada foi substituído.")
    _mkdir_durable(workspace)
    for name in ("pendentes", "tentativas", "compactados", "logs"):
        _mkdir_durable(_real(workspace / name))
    with _lock(workspace / "lock"):
        create = not journal.exists()
        if not create:
            _signature(journal)
            with journal.open("rb") as stream:
                header = stream.read(100)
            if header[:16] != b"SQLite format 3\0" or int.from_bytes(header[68:72], "big") != APPLICATION_ID:
                raise FlattenError("Registro de progresso desconhecido; preserve os arquivos.")
        for suffix in ("-wal", "-shm"):
            if Path(str(journal) + suffix).exists():
                raise FlattenError("Há WAL/SHM pendente no progresso; preserve os arquivos.")
        connection = sqlite3.connect(journal)
        try:
            connection.execute("PRAGMA trusted_schema=OFF")
            connection.execute("PRAGMA synchronous=EXTRA")
            connection.execute("PRAGMA journal_mode=DELETE")
            if create:
                with connection:
                    connection.execute(f"PRAGMA application_id={APPLICATION_ID}")
                    connection.execute("CREATE TABLE settings(root TEXT NOT NULL,format INTEGER NOT NULL)")
                    connection.execute("INSERT INTO settings VALUES(?,1)", (str(root),))
                    connection.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY,state TEXT NOT NULL,data TEXT NOT NULL)")
                    connection.execute("CREATE TABLE moves(token TEXT PRIMARY KEY,source TEXT NOT NULL UNIQUE,destination TEXT NOT NULL UNIQUE,"
                                       "signature TEXT NOT NULL,kind TEXT NOT NULL,done INTEGER NOT NULL)")
            if connection.execute("SELECT root,format FROM settings").fetchall() != [(str(root), 1)]:
                raise FlattenError("O progresso pertence a outra pasta ou versão; preserve-o.")
            with connection:
                connection.execute("CREATE INDEX IF NOT EXISTS idx_moves_done ON moves(done)")
            organizer = _Organizer(root, backup, workspace, connection, max_depth, progress, batch_files)
            return organizer.run()
        finally:
            connection.close()
