"""Check tracked originals before a fresh rebuild, without reading records."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import unicodedata

from .acervo_diagnostics import _real
from .acervo_excel_check import _connect, _database_identity, _settings
from .acervo_import import LOCK_NAME, _lock, _same_moved, _signature


STATES = frozenset({"importando", "carregado", "movendo", "movido"})


class AcervoSourceAuditError(ValueError):
    def __init__(self, message, *, reason):
        super().__init__(message)
        self.reason = reason


def _failure(reason):
    return AcervoSourceAuditError("Nao foi possivel conferir as fontes com seguranca.", reason=reason)


def _key(name):
    return unicodedata.normalize("NFC", name).casefold()


def _reserved(root):
    result = {}
    for name in ("backup", "SALVOS"):
        matches = [path for path in root.iterdir() if _key(path.name) == _key(name)]
        if len(matches) > 1:
            raise _failure("ambiguous_reserved_folder")
        path = _real(matches[0] if matches else root / name)
        if path.exists() and (not path.is_dir() or path.stat().st_dev != root.stat().st_dev):
            raise _failure("invalid_reserved_folder")
        result[name] = path
    return result


def _path(root, relative):
    if (not isinstance(relative, str) or not relative or "\0" in relative
            or Path(relative).is_absolute() or ".." in Path(relative).parts):
        raise _failure("unsafe_source_path")
    try:
        target = _real(root / relative)
    except ValueError:
        raise _failure("unsafe_source_path") from None
    if target == root or not target.is_relative_to(root):
        raise _failure("unsafe_source_path")
    for parent in target.parents:
        if parent == root:
            break
        if os.path.ismount(parent):
            raise _failure("unsafe_source_path")
    return target


def _saved_signature(value):
    try:
        expected = json.loads(value)
    except (TypeError, ValueError):
        raise _failure("invalid_source_signature") from None
    if (not isinstance(expected, list) or len(expected) != 4
            or any(type(part) is not int for part in expected)
            or any(part < 0 for part in expected[:3])):
        raise _failure("invalid_source_signature")
    return expected


def _root(settings):
    try:
        root = _real(settings["raiz"])
    except (OSError, ValueError):
        raise _failure("unsafe_source_root") from None
    if (str(root) != settings["raiz"] or not root.is_dir()
            or root == Path(root.anchor) or root == Path.home().resolve()
            or (root / ".git").exists() or _key(root.name) in {"backup", "salvos"}):
        raise _failure("unsafe_source_root")
    return root


def _lock_guard(root):
    path = _real(root / LOCK_NAME)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise _failure("unsafe_lock_file")
    return path


def _check_controls(connection):
    # These checks traverse only the two small physical control trees, never
    # registros, its pages, or the complete database's allocation map.
    for table in ("configuracao", "fontes"):
        rows = connection.execute(f"PRAGMA main.quick_check('{table}')")
        first = rows.fetchone()
        if first != ("ok",) or rows.fetchone() is not None:
            raise _failure("control_integrity_failed")


def audit_sources(database, *, progress=None):
    """Compare every tracked original's metadata before rebuilding separately.

    This checks availability, not source contents or readability. It reads only
    ``configuracao`` and ``fontes`` from the old database; even a damaged
    ``registros`` tree is never traversed. The root's existing importer lock is
    acquired, but no source, database, sidecar or archive is moved or changed.
    Sources already moving/moved need explicit reconciliation because SALVOS
    is excluded from a fresh importer inventory.
    """
    if progress is not None and not callable(progress):
        raise _failure("invalid_progress_callback")
    database = _real(database)
    before = _database_identity(database)
    with closing(_connect(database)) as connection:
        initial = _settings(connection)
    root = _root(initial)

    def emit(stage, **values):
        if progress:
            progress({"stage": stage, **values})

    report = {"scope": "tracked_source_availability", "status": "not_ready",
              "ready_for_fresh_rebuild": False, "expected_sources": 0, "checked_sources": 0,
              "files_present": 0, "files_missing": 0, "files_changed": 0,
              "files_in_SALVOS": 0, "sources_requiring_reconcile": 0,
              "states": {state: 0 for state in sorted(STATES)}, "issues": [],
              "source_contents_read": False, "registros_scanned": False}

    def issue(source_id, reason, error=None):
        entry = {"source_id": source_id, "reason": reason}
        if isinstance(error, OSError) and type(error.errno) is int:
            entry["errno"] = error.errno
        report["issues"].append(entry)
        emit("source_audit_issue", **entry)

    with _lock(_lock_guard(root)):
        if _database_identity(database) != before:
            raise _failure("database_changed")
        reserved = _reserved(root)
        device = root.stat().st_dev
        seen = set()
        with closing(_connect(database)) as connection:
            _check_controls(connection)
            if _settings(connection) != initial:
                raise _failure("configuration_changed")
            report["expected_sources"] = connection.execute("SELECT count(*) FROM fontes").fetchone()[0]
            emit("source_audit_starting", expected_sources=report["expected_sources"])
            for source_id, relative, destination, state, signature in connection.execute(
                    "SELECT id,caminho,destino,estado,assinatura FROM fontes ORDER BY id"):
                if type(source_id) is not int or not 0 < source_id <= 2**63 - 1:
                    raise _failure("invalid_source_metadata")
                report["checked_sources"] += 1
                if state not in STATES:
                    issue(source_id, "invalid_source_state")
                    continue
                report["states"][state] += 1
                relocating = state in {"movendo", "movido"}
                if relocating:
                    report["sources_requiring_reconcile"] += 1
                    issue(source_id, "saved_sources_require_reconcile")
                try:
                    expected = _saved_signature(signature)
                    source = _path(root, relative)
                    if (source in seen or source == database or source == root / LOCK_NAME
                            or source == root / (root.name + ".sqlite")
                            or any(source.is_relative_to(folder) for folder in reserved.values())):
                        raise _failure("source_excluded_from_fresh_inventory")
                    seen.add(source)
                    try:
                        actual = _signature(source)
                    except FileNotFoundError:
                        report["files_missing"] += 1
                        issue(source_id, "source_missing")
                    else:
                        report["files_present"] += 1
                        if actual[0] != device:
                            raise _failure("unsafe_source_path")
                        if actual != expected:
                            report["files_changed"] += 1
                            issue(source_id, "source_changed")
                except AcervoSourceAuditError as error:
                    issue(source_id, error.reason)
                except OSError as error:
                    issue(source_id, "source_unreadable", error)
                except ValueError:
                    issue(source_id, "unsafe_source_path")
                if destination is not None:
                    try:
                        saved = _path(root, destination)
                        if saved.parent != reserved["SALVOS"]:
                            raise _failure("unsafe_destination_path")
                        if saved.exists():
                            actual_saved = _signature(saved)
                            if actual_saved[0] != device:
                                raise _failure("unsafe_destination_path")
                            report["files_in_SALVOS"] += 1
                            if not _same_moved(saved, _saved_signature(signature)):
                                issue(source_id, "saved_source_changed")
                            if not relocating:
                                issue(source_id, "unexpected_saved_source")
                        elif relocating:
                            issue(source_id, "saved_source_missing")
                    except AcervoSourceAuditError as error:
                        issue(source_id, error.reason)
                    except OSError as error:
                        issue(source_id, "saved_source_unreadable", error)
                    except ValueError:
                        issue(source_id, "unsafe_destination_path")
                elif relocating:
                    issue(source_id, "missing_saved_destination")
                if report["checked_sources"] % 100 == 0:
                    emit("source_audit_progress", checked_sources=report["checked_sources"],
                         expected_sources=report["expected_sources"])
            if report["checked_sources"] != report["expected_sources"]:
                raise _failure("source_count_changed")
        if _database_identity(database) != before:
            raise _failure("database_changed")
    report["ready_for_fresh_rebuild"] = not report["issues"]
    if report["ready_for_fresh_rebuild"]:
        report["status"] = "ready"
    emit("source_audit_complete", **report)
    return report
