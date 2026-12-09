"""Read complete pending Excel sources without changing archive databases."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import struct
import sys
import sysconfig
import time

from .acervo_diagnostics import _header, _identity, _real, _sidecars, persist_report
from .acervo_import import APPLICATION_ID, LOCK_NAME, _lock, _signature
from .acervo_isolation import isolated_source
from .acervo_types import AcervoReadError
from .acervo_reader_errors import sanitize_worker_error


REASONS = frozenset({"invalid_database_header", "foreign_database", "sidecar_present",
                     "wal_or_unknown_mode", "invalid_control_tables", "invalid_configuration",
                     "invalid_progress_callback", "unsafe_source_root", "database_changed",
                     "configuration_changed", "unsafe_source_path", "source_changed", "source_incomplete",
                     "invalid_source_selection", "source_not_pending", "invalid_xml_backend", "invalid_source_metadata",
                     "unsafe_private_report", "private_report_exists"})

PRIVATE_DIAGNOSTIC_BYTES = 8192 + 64
NATIVE_FRAME_LIMIT = 50


class AcervoExcelCheckError(ValueError):
    def __init__(self, message, *, reason):
        super().__init__(message)
        self.reason = reason


def technical_error(error):
    """Return bounded technical fields, never cell values or child diagnostics."""
    result = {"exception": type(error).__name__[:80]}
    if isinstance(error, AcervoExcelCheckError) and error.reason in REASONS:
        result["reason"] = error.reason
    details = getattr(error, "details", None)
    if isinstance(details, dict):
        for name in ("child_exit_code", "signal"):
            value = details.get(name)
            if type(value) is int and -(2**31) <= value < 2**31:
                result[name] = value
        for name in ("signal_name", "protocol_error"):
            value = details.get(name)
            if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_]{1,64}", value):
                result[name] = value
        worker_error = sanitize_worker_error(details.get("worker_error"))
        if worker_error is not None:
            result["worker_error"] = worker_error
    return result


def _private_target(output, root, database):
    """Keep generated diagnostics outside every imported source directory."""
    try:
        target = _real(output)
    except (OSError, ValueError):
        raise AcervoExcelCheckError("Destino privado inseguro.", reason="unsafe_private_report") from None
    forbidden = {database, *(Path(str(database) + suffix) for suffix in ("-journal", "-wal", "-shm"))}
    if target.is_relative_to(root) or target in forbidden or target.suffix.casefold() != ".json":
        raise AcervoExcelCheckError("Use um relatorio JSON fora da pasta dos dados.", reason="unsafe_private_report")
    if target.exists():
        raise AcervoExcelCheckError("O relatorio ja existe; nada foi sobrescrito.", reason="private_report_exists")
    parent = target.parent
    while not parent.exists():
        parent = parent.parent
    if not parent.is_dir():
        raise AcervoExcelCheckError("A pasta do relatorio e invalida.", reason="unsafe_private_report")
    return target


def _private_diagnostic(error):
    """Only the explicit private file may contain bounded worker stderr."""
    details = getattr(error, "details", None)
    if not isinstance(details, dict):
        return {}
    result = {}
    value = details.get("diagnostic")
    if isinstance(value, str):
        raw = value.encode("utf-8", errors="backslashreplace")
        value = raw[:PRIVATE_DIAGNOSTIC_BYTES].decode("utf-8", errors="ignore")
        result["diagnostic"] = "".join(char if char in "\n\t" or ord(char) >= 32 and ord(char) != 127 else "?"
                                          for char in value)
        result["diagnostic_capture_truncated"] = len(raw) > PRIVATE_DIAGNOSTIC_BYTES
    size = details.get("diagnostic_bytes")
    if type(size) is int and 0 <= size <= 2**63 - 1:
        result["diagnostic_bytes"] = size
    if type(details.get("diagnostic_truncated")) is bool:
        result["diagnostic_truncated"] = details["diagnostic_truncated"]
    if details.get("diagnostic_layout") in ("complete", "head_tail"):
        result["diagnostic_layout"] = details["diagnostic_layout"]
    return result


def _allocator_findings(diagnostic):
    """Classify exact CPython debug-hook fatalities without copying memory."""
    findings = set()
    messages = {"bad leading pad byte": "forbidden_preceding",
                "bad trailing pad byte": "forbidden_trailing",
                "Python memory allocator called without holding the GIL": "allocator_gil_missing"}
    for line in diagnostic.splitlines():
        match = re.fullmatch(r"Fatal Python error: _PyMem_Debug(?:Raw)?(?:Malloc|Calloc|Realloc|Free): (.+)", line)
        if match is None:
            continue
        message = match[1]
        if message in messages:
            findings.add(messages[message])
        elif re.fullmatch(r"bad ID: Allocated using API '[^\r\n]', verified using API '[rom]'", message):
            findings.add("allocator_api_mismatch")
    return sorted(findings)


def _trusted_code_roots():
    paths = sysconfig.get_paths()
    candidates = [paths[key] for key in ("stdlib", "platstdlib", "purelib", "platlib") if paths.get(key)]
    candidates.extend((Path(__file__).resolve().parent, Path(__file__).resolve().parents[1] / "scripts"))
    return tuple(path for path in {Path(value).resolve() for value in candidates} if path != Path(path.anchor))


def _native_trace(diagnostic):
    """Parse only faulthandler frame metadata, never code, locals or messages."""
    frames = []
    active = False
    collecting = False
    trusted = _trusted_code_roots()
    for line in diagnostic.splitlines():
        if re.fullmatch(r"Current thread 0x[0-9a-fA-F]+ \(most recent call first\):", line):
            active = True
            continue
        if not active:
            continue
        if line == "  Garbage-collecting" and not frames and not collecting:
            collecting = True
            continue
        match = re.fullmatch(r'  File "([^"\r\n]{1,4096})", line ([0-9]{1,10}) in '
                             r'([A-Za-z_][A-Za-z0-9_]{0,99}|<module>|<genexpr>|<listcomp>|<dictcomp>|<setcomp>)', line)
        if match is None:
            # Do not turn a later traceback, warning or another thread into
            # frames belonging to the thread which raised the fatal signal.
            break
        number = int(match[2])
        try:
            code = Path(match[1])
            resolved = code.resolve()
            filename = resolved.name
            allowed = code.is_absolute() and resolved.is_file() and any(resolved.is_relative_to(root) for root in trusted)
        except (OSError, ValueError):
            allowed = False
        if (allowed and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,79}\.py", filename)
                and 0 < number <= 2**31 - 1):
            frames.append({"file": filename, "line": number, "function": match[3]})
        if len(frames) == NATIVE_FRAME_LIMIT:
            break
    return ({"native_frames": frames, "native_garbage_collecting": collecting}
            if frames or collecting else {})


def _database_identity(database):
    identity = _identity(database)
    with database.open("rb") as stream:
        header = _header(stream.read(100))
    if not header["sqlite_magic"] or header["bytes_read"] != 100:
        raise AcervoExcelCheckError("Cabecalho SQLite invalido.", reason="invalid_database_header")
    if header.get("application_id") != APPLICATION_ID:
        raise AcervoExcelCheckError("Banco sem identificacao esperada.", reason="foreign_database")
    if _sidecars(database):
        raise AcervoExcelCheckError("Banco com journal/WAL; leitura recusada.", reason="sidecar_present")
    if (header.get("read_version"), header.get("write_version")) != (1, 1):
        raise AcervoExcelCheckError("Banco em WAL ou modo desconhecido.", reason="wal_or_unknown_mode")
    return identity


def _connect(database):
    connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True,
                                 isolation_level=None, timeout=30)
    try:
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.execute("PRAGMA query_only=ON")
        connection.execute("PRAGMA mmap_size=0")
        connection.execute("PRAGMA cache_size=-16384")
        connection.execute("BEGIN")
        entries = {row[1]: row[2] for row in connection.execute("PRAGMA main.table_list")
                   if row[0] == "main"}
        if any(entries.get(name) != "table" for name in ("configuracao", "fontes")):
            raise AcervoExcelCheckError("Controles fisicos esperados nao foram encontrados.",
                                        reason="invalid_control_tables")
        return connection
    except BaseException:
        connection.close()
        raise


def _settings(connection):
    result = dict(connection.execute("SELECT chave,valor FROM configuracao "
                                     "WHERE chave IN ('raiz','formato','encoding')"))
    if (result.get("formato") != "1" or not isinstance(result.get("raiz"), str)
            or not isinstance(result.get("encoding"), str) or not result["encoding"]):
        raise AcervoExcelCheckError("Configuracao do acervo invalida.", reason="invalid_configuration")
    return result


def check_pending_excel(database, *, source_ids=None, xml_backend="default", private_report=None, progress=None):
    """Preflight whole incomplete XLS/XLSX using workers from this interpreter.

    Only small control tables are read from the old database. The original
    ``registros`` tree is neither scanned nor used as a source of values.
    """
    if progress is not None and not callable(progress):
        raise AcervoExcelCheckError("Callback de progresso invalido.", reason="invalid_progress_callback")
    if xml_backend not in ("default", "python"):
        raise AcervoExcelCheckError("Backend XML de diagnostico invalido.", reason="invalid_xml_backend")
    if source_ids is not None:
        if (not isinstance(source_ids, (list, tuple, set, frozenset)) or not 1 <= len(source_ids) <= 100
                or any(type(value) is not int or not 0 < value <= 2**63 - 1 for value in source_ids)):
            raise AcervoExcelCheckError("Selecione ate 100 IDs positivos de fontes.",
                                        reason="invalid_source_selection")
        source_ids = sorted(set(source_ids))
    database = _real(database)
    before = _database_identity(database)
    # Read only enough control metadata to locate the lock belonging to the
    # original source root, then reopen a fresh snapshot after obtaining it.
    with closing(_connect(database)) as connection:
        initial = _settings(connection)
    try:
        root = _real(initial["raiz"])
    except ValueError:
        raise AcervoExcelCheckError("Pasta original registrada usa caminho inseguro.",
                                    reason="unsafe_source_root") from None
    if (not root.is_dir() or str(root) != initial["raiz"] or root == Path(root.anchor)
            or root == Path.home().resolve() or (root / ".git").exists()
            or root.name.casefold() in ("backup", "salvos")):
        raise AcervoExcelCheckError("Pasta original registrada invalida, reservada ou ausente.",
                                    reason="unsafe_source_root")

    def emit(stage, **values):
        if progress:
            progress({"stage": stage, **values})

    report = {"status": "passed", "python": sys.version.split()[0], "sources": [],
              "checked": 0, "passed": 0, "failed": 0,
              "scope": "pending_excel" if source_ids is None else "selected_pending_excel",
              "xml_backend": xml_backend}
    target = _private_target(private_report, root, database) if private_report is not None else None
    private_sources = []
    started = datetime.now(timezone.utc).isoformat() if target is not None else None
    with _lock(root / LOCK_NAME):
        if target is not None:
            target = _private_target(target, root, database)
        if _database_identity(database) != before:
            raise AcervoExcelCheckError("Banco mudou antes da verificacao; leitura interrompida.",
                                        reason="database_changed")
        with closing(_connect(database)) as connection:
            settings = _settings(connection)
            if settings != initial:
                raise AcervoExcelCheckError("Configuracao mudou antes da verificacao.",
                                            reason="configuration_changed")
            statement = ("SELECT id,caminho,formato,assinatura FROM fontes "
                         "WHERE estado='importando' AND formato IN ('xls','xlsx')")
            if source_ids is not None:
                statement += " AND id IN (" + ",".join("?" for _ in source_ids) + ")"
            sources = connection.execute(statement + " ORDER BY id", source_ids or ()).fetchall()
            if any(type(source[0]) is not int or not 0 < source[0] <= 2**63 - 1 for source in sources):
                raise AcervoExcelCheckError("Identificador de fonte invalido.", reason="invalid_source_metadata")
            if source_ids is not None and {source[0] for source in sources} != set(source_ids):
                raise AcervoExcelCheckError("Um ID selecionado nao e uma fonte Excel pendente.",
                                            reason="source_not_pending")
        emit("excel_check_starting", sources=len(sources), python=report["python"], scope=report["scope"],
             xml_backend=xml_backend)
        for source_id, relative, kind, saved_signature in sources:
            effective_backend = xml_backend if kind == "xlsx" else "default"
            entry = {"source_id": source_id, "format": kind, "rows": 0, "status": "failed",
                     "xml_backend": effective_backend}
            private_details = {}
            source_started = time.monotonic()
            emit("excel_checking", source_id=source_id, format=kind)
            try:
                if (type(source_id) is not int or not isinstance(relative, str) or not relative
                        or Path(relative).is_absolute() or ".." in Path(relative).parts):
                    raise AcervoExcelCheckError("Caminho de fonte invalido.", reason="unsafe_source_path")
                try:
                    source = _real(root / relative)
                except ValueError:
                    raise AcervoExcelCheckError("Caminho de fonte inseguro.",
                                                reason="unsafe_source_path") from None
                if not source.is_relative_to(root):
                    raise AcervoExcelCheckError("Fonte fora da pasta original.", reason="unsafe_source_path")
                expected = json.loads(saved_signature)
                if (not isinstance(expected, list) or len(expected) != 4
                        or any(type(value) is not int for value in expected)
                        or _signature(source) != expected):
                    raise AcervoExcelCheckError("Fonte alterada desde o checkpoint.", reason="source_changed")
                completed = False
                backend_options = {"xml_backend": effective_backend} if effective_backend != "default" else {}
                if target is not None:
                    backend_options["diagnostic_head_tail"] = True
                with closing(isolated_source(source, kind=kind, encoding=settings["encoding"],
                                             checkpoint=None, **backend_options)) as reader:
                    for record in reader:
                        if completed:
                            raise AcervoReadError("Registros apos o fim do leitor.")
                        if record.tipo == "controle":
                            completed = record.checkpoint.get("done") is True
                            if not completed:
                                raise AcervoReadError("Conclusao do leitor invalida.")
                        elif record.tipo == ("xls" if kind == "xls" else "registro"):
                            entry["rows"] += 1
                        else:
                            raise AcervoReadError("Tipo inesperado no leitor Excel.")
                if not completed:
                    raise AcervoExcelCheckError("Fonte incompleta durante a leitura.", reason="source_incomplete")
                if _signature(_real(source)) != expected:
                    raise AcervoExcelCheckError("Fonte alterada durante a leitura.", reason="source_changed")
                entry["status"] = "passed"
            except (OSError, ValueError, sqlite3.Error) as error:
                entry.update(technical_error(error))
                if target is not None:
                    private_details = _private_diagnostic(error)
                    findings = _allocator_findings(private_details.get("diagnostic", ""))
                    if findings:
                        entry["allocator_findings"] = findings
                    if entry.get("signal", 0) > 0:
                        entry.update(_native_trace(private_details.get("diagnostic", "")))
            if target is not None:
                private_sources.append({**entry, "elapsed_seconds": round(time.monotonic() - source_started, 3),
                                        "details": private_details})
            report["sources"].append(entry)
            report["checked"] += 1
            report[entry["status"]] += 1
            emit("excel_source_checked", **entry)
        if _database_identity(database) != before:
            raise AcervoExcelCheckError("Banco mudou durante a verificacao.", reason="database_changed")
        if report["failed"]:
            report["status"] = "failed"
        if target is not None:
            # Repeat all destination checks while the source lock remains
            # held. Publication itself also refuses an intervening collision.
            target = _private_target(target, root, database)
            private = {**report, "sources": private_sources, "started_at": started,
                       "finished_at": datetime.now(timezone.utc).isoformat(),
                       "runtime": {"python_version": sys.version[:512], "implementation": sys.implementation.name,
                                   "pointer_bits": struct.calcsize("P") * 8, "sqlite_version": sqlite3.sqlite_version,
                                   "parent_pid": os.getpid()},
                       "diagnostic_policy": "bounded_worker_stderr_private_only"}
            report["private_report"] = str(persist_report(database, private, target))
    emit("excel_check_complete", **report)
    return report
