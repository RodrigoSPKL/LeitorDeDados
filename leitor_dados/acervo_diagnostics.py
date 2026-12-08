"""Read-only SQLite metadata diagnostics and private, non-overwriting reports.

The default checks only the archive's small control tables. It does not certify
the records table or run a complete integrity scan unless explicitly requested.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import stat
import struct
import sys
import tempfile
import unicodedata
import uuid

from .contacts_import import _publish, _sync_directory
from .sqlite_errors import sqlite_error_details


CONTROL_TABLES = ("configuracao", "fontes", "lotes")
CONFIG_KEYS = ("formato", "geracao", "verificada", "estado")
MESSAGE_BYTES = 4096


class AcervoDiagnosticError(ValueError):
    pass


def _real(path):
    path = Path(path).absolute()
    if (path != path.resolve() or path.is_symlink()
            or getattr(path, "is_junction", lambda: False)()
            or any(parent.is_symlink() or getattr(parent, "is_junction", lambda: False)()
                   for parent in path.parents)):
        raise AcervoDiagnosticError("Use caminhos reais, sem links ou componentes '..'.")
    return path


def _identity(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or path.is_symlink() or getattr(path, "is_junction", lambda: False)()):
        raise AcervoDiagnosticError("O banco precisa ser arquivo regular, sem links.")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _error(error, operation, **values):
    result = {"operation": operation, "exception": type(error).__name__, **values}
    if isinstance(error, sqlite3.Error):
        result.update(sqlite_error_details(error))
    if isinstance(error, OSError) and error.errno is not None:
        result["errno"] = error.errno
    return result


def _bounded(value):
    if not isinstance(value, str):
        return "[non-text diagnostic]", True
    raw = value.encode("utf-8", errors="backslashreplace")
    truncated = len(raw) > MESSAGE_BYTES
    result = raw[:MESSAGE_BYTES].decode("utf-8", errors="ignore")
    return result, truncated


def _mkdir(path):
    path = _real(path)
    missing, current = [], path
    while not current.exists():
        missing.append(current)
        current = current.parent
    if not current.is_dir():
        raise AcervoDiagnosticError("O diretorio do relatorio nao e uma pasta.")
    for directory in reversed(missing):
        directory.mkdir(mode=0o700)
        _sync_directory(directory)
        _sync_directory(directory.parent)
    if not path.is_dir():
        raise AcervoDiagnosticError("O diretorio do relatorio nao e uma pasta.")


def _backup(root):
    def canonical(name):
        return unicodedata.normalize("NFC", name).casefold()
    matches = [path for path in root.iterdir() if canonical(path.name) == "backup"]
    if len(matches) > 1:
        raise AcervoDiagnosticError("Ha nomes equivalentes para backup; relatorio nao gravado.")
    result = _real(matches[0] if matches else root / "backup")
    if result.exists() and not result.is_dir():
        raise AcervoDiagnosticError("backup precisa ser uma pasta real.")
    return result


def persist_report(database, report, output=None):
    """Persist only a new private report; never overwrite a database or source."""
    database = _real(database)
    if output is None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        target = _backup(database.parent) / "diagnostico-acervo" / (stamp + "-" + uuid.uuid4().hex[:12] + ".json")
    else:
        target = _real(output)
    target = _real(target)
    forbidden = {database, *(Path(str(database) + suffix) for suffix in ("-journal", "-wal", "-shm"))}
    if target in forbidden or target.exists():
        raise AcervoDiagnosticError("O destino do relatorio ja existe ou pertence ao banco; nada foi sobrescrito.")
    content = {**report, "report_path": str(target)} if isinstance(report, dict) else report
    payload = (json.dumps(content, ensure_ascii=True, allow_nan=False, indent=2) + "\n").encode("ascii")
    _mkdir(target.parent)
    partial = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", prefix=".diagnostico-", suffix=".tmp",
                                         dir=target.parent, delete=False) as stream:
            partial = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        _publish(partial, target)
        partial = None
        _sync_directory(target.parent)
        return target
    finally:
        if partial is not None and partial.exists():
            partial.unlink()  # Only the private file created by this invocation.


def _sidecars(database):
    result = []
    for suffix in ("-journal", "-wal", "-shm"):
        path = Path(str(database) + suffix)
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        result.append({"suffix": suffix, "size_bytes": info.st_size,
                       "mtime_ns": info.st_mtime_ns, "regular": stat.S_ISREG(info.st_mode)
                       and not path.is_symlink() and not getattr(path, "is_junction", lambda: False)()
                       and info.st_nlink == 1})
    return result


def _header(raw):
    result = {"bytes_read": len(raw), "sqlite_magic": raw[:16] == b"SQLite format 3\0"}
    if len(raw) < 100 or not result["sqlite_magic"]:
        return result
    page = struct.unpack_from(">H", raw, 16)[0]
    result.update(page_size=65536 if page == 1 else page,
                  write_version=raw[18], read_version=raw[19])
    for name, offset in (("change_counter", 24), ("page_count", 28), ("freelist_first", 32),
                         ("freelist_count", 36), ("schema_cookie", 40), ("schema_format", 44),
                         ("encoding", 56), ("user_version", 60), ("application_id", 68),
                         ("version_valid_for", 92), ("sqlite_version_number", 96)):
        result[name] = struct.unpack_from(">I", raw, offset)[0]
    return result


def diagnose_database(database, *, check="metadata", max_errors=10, output=None, progress=None):
    """Inspect control tables by default; complete quick_check is explicit only.

    Any journal/WAL/SHM or WAL header defers SQL inspection entirely, so even
    sidecar creation or automatic journal handling cannot modify source files.
    ``max_errors`` limits diagnostics, not runtime or pages visited.
    """
    if check not in ("metadata", "full"):
        raise AcervoDiagnosticError("check precisa ser metadata ou full.")
    if type(max_errors) is not int or not 1 <= max_errors <= 1000:
        raise AcervoDiagnosticError("max-errors precisa estar entre 1 e 1000.")
    if progress is not None and not callable(progress):
        raise AcervoDiagnosticError("O callback de progresso precisa ser uma funcao.")
    database = _real(database)
    before = _identity(database)
    report = {"database": str(database), "check": check,
              "scope": "metadata_only" if check == "metadata" else "database",
              "started_at": datetime.now(timezone.utc).isoformat(),
              "runtime": {"python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version},
              "file": {"size_bytes": before[2], "mtime_ns": before[3]},
              "sidecars": _sidecars(database), "configuration": {}, "fontes_summary": [],
              "checks": [], "errors": [], "database_changed": False}

    def emit(stage, **values):
        if progress:
            progress({"stage": stage, **values})

    def failed(error, operation, **values):
        entry = _error(error, operation, **values)
        report["errors"].append(entry)
        emit("diagnostic_error", **entry)

    with database.open("rb") as stream:
        header = _header(stream.read(100))
    report["file"]["header"] = header
    emit("diagnostic_starting", database=str(database), check=check, scope=report["scope"])
    refused = None
    if not header["sqlite_magic"] or header["bytes_read"] < 100:
        refused = "invalid_sqlite_header"
    elif report["sidecars"]:
        refused = "sidecar_present"
    elif (header["write_version"], header["read_version"]) != (1, 1):
        refused = "writeaheadlog_or_unknown_mode"
    if refused:
        failed(AcervoDiagnosticError(), "open", reason=refused)
    else:
        try:
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True,
                                         isolation_level=None, timeout=30)) as connection:
                connection.execute("PRAGMA trusted_schema=OFF")
                connection.execute("PRAGMA query_only=ON")
                connection.execute("PRAGMA mmap_size=0")
                connection.execute("PRAGMA cache_size=-65536")
                report["runtime"]["sqlite_source_id"] = connection.execute("SELECT sqlite_source_id()").fetchone()[0]
                # An explicit read snapshot; no commit, DDL or database write.
                connection.execute("BEGIN")
                if check == "full":
                    targets = (None,)
                else:
                    entries = {row[1]: row[2] for row in connection.execute("PRAGMA main.table_list") if row[0] == "main"}
                    targets = []
                    for name in CONTROL_TABLES:
                        if entries.get(name) == "table":
                            targets.append(name)
                        else:
                            failed(AcervoDiagnosticError(), "table_type", table=name, reason="missing_or_nonphysical_control_table")
                    if entries.get("configuracao") == "table":
                        try:
                            placeholders = ",".join("?" for _ in CONFIG_KEYS)
                            rows = connection.execute(f"SELECT chave,valor FROM configuracao WHERE chave IN ({placeholders})", CONFIG_KEYS)
                            report["configuration"] = {name: _bounded(value)[0] for name, value in rows}
                        except sqlite3.Error as error:
                            failed(error, "configuration")
                    if entries.get("fontes") == "table":
                        try:
                            rows = connection.execute("SELECT estado,count(*),coalesce(sum(linhas),0) FROM fontes GROUP BY estado")
                            report["fontes_summary"] = [{"estado": _bounded(state)[0], "arquivos": count, "linhas": lines}
                                                        for state, count, lines in rows]
                        except sqlite3.Error as error:
                            failed(error, "fontes_summary")
                for table in targets:
                    emit("diagnostic_checking", table=table, check="quick_check", max_errors=max_errors)
                    result = {"table": table, "ok": False, "messages": [], "truncated": False}
                    try:
                        statement = f"PRAGMA main.quick_check({max_errors})" if table is None else f"PRAGMA main.quick_check('{table}')"
                        for row in connection.execute(statement):
                            message, cut = _bounded(row[0])
                            if len(result["messages"]) >= max_errors:
                                result["truncated"] = True
                                break
                            result["messages"].append(message)
                            result["truncated"] |= cut
                            if message != "ok":
                                emit("diagnostic_finding", table=table, message=message)
                        result["ok"] = result["messages"] == ["ok"] and not result["truncated"]
                        if not result["ok"] and len(result["messages"]) >= max_errors:
                            result["truncated"] = True
                    except sqlite3.Error as error:
                        failed(error, "quick_check", table=table)
                    report["checks"].append(result)
        except sqlite3.Error as error:
            failed(error, "open_or_schema")
    try:
        report["database_changed"] = _identity(database) != before or _sidecars(database) != report["sidecars"]
    except (OSError, AcervoDiagnosticError) as error:
        report["database_changed"] = True
        failed(error, "final_identity")
    if report["database_changed"]:
        report["errors"].append({"operation": "final_identity", "reason": "database_changed_during_diagnostic"})
    if report["errors"]:
        report["status"] = "error"
    elif any(not item["ok"] for item in report["checks"]):
        report["status"] = "issues"
    else:
        report["status"] = "metadata_checked" if check == "metadata" else "ok"
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    try:
        report["report_path"] = str(persist_report(database, report, output))
    except (OSError, ValueError) as error:
        failed(error, "persist_report")
        report["status"] = "error"
    emit("diagnostic_complete", **report)
    return report
