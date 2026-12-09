"""Replay a bounded uncommitted CSV/text tail; never write records/checkpoints."""
from __future__ import annotations

from contextlib import closing
import json
import sqlite3
import sys

from .acervo_diagnostics import _real
from .acervo_excel_check import _connect, _database_identity, _settings
from .acervo_import import _json, _lock, _signature
from .acervo_reader_errors import ENCODINGS, worker_error_details
from .acervo_readers import read_source
from .acervo_source_audit import _failure, _lock_guard, _path, _reserved, _root, _saved_signature


def _invalid_bytes(error):
    seen = set()
    for _ in range(6):
        if error is None or id(error) in seen:
            break
        seen.add(id(error))
        if isinstance(error, UnicodeDecodeError) and isinstance(error.object, bytes):
            return error.object[error.start:min(error.end, error.start + 4)].hex()
        error = error.__cause__ or error.__context__
    return None


def check_pending_text(database, *, max_records=100001, max_mib=128, progress=None):
    """Use the saved decoder and cookie, with the original importer runtime.

    Success over a bounded tail is not certification of the remaining file.
    Error byte positions are decoder-buffer-relative, never whole-file offsets.
    """
    if (type(max_records) is not int or not 1 <= max_records <= 1000000
            or type(max_mib) is not int or not 1 <= max_mib <= 512
            or progress is not None and not callable(progress)):
        raise _failure("invalid_probe_limits")
    database = _real(database)
    before = _database_identity(database)
    with closing(_connect(database)) as connection:
        settings = _settings(connection)
    root = _root(settings)

    def emit(stage, **values):
        if progress:
            progress({"stage": stage, **values})

    report = {"scope": "pending_text_checkpoint_window", "python": sys.version.split()[0],
              "max_records": max_records, "max_mib": max_mib, "checked": 0, "failed": 0,
              "windows": 0, "completed_tails": 0, "sources": [], "records_written": 0}
    with _lock(_lock_guard(root)):
        if _database_identity(database) != before:
            raise _failure("database_changed")
        reserved = _reserved(root)
        with closing(_connect(database)) as connection:
            if _settings(connection) != settings:
                raise _failure("configuration_changed")
            sources = connection.execute(
                "SELECT id,caminho,formato,assinatura,checkpoint,linhas FROM fontes "
                "WHERE estado='importando' AND formato IN ('csv','text') ORDER BY id").fetchall()
            if any(type(source[0]) is not int or not 0 < source[0] <= 2**63 - 1
                   or type(source[5]) is not int or not 0 <= source[5] <= 2**63 - 1 for source in sources):
                raise _failure("invalid_source_metadata")
        emit("text_check_starting", sources=len(sources), python=report["python"],
             max_records=max_records, max_mib=max_mib)
        for source_id, relative, kind, signature, checkpoint, confirmed in sources:
            entry = {"source_id": source_id, "format": kind, "records_examined": 0,
                     "checkpoint_rows": confirmed, "status": "failed", "checkpoint_reused": False}
            emit("text_checking", source_id=source_id, format=kind)
            try:
                path = _path(root, relative)
                if path == database or any(path.is_relative_to(folder) for folder in reserved.values()):
                    raise _failure("source_excluded_from_fresh_inventory")
                expected = _saved_signature(signature)
                if _signature(path) != expected:
                    raise _failure("source_changed")
                entry["size_bytes"] = expected[2]
                saved = json.loads(checkpoint) if checkpoint else None
                if saved is not None and not isinstance(saved, dict):
                    raise _failure("invalid_source_checkpoint")
                entry["checkpoint_reused"] = bool(saved)
                selected = (saved or {}).get("encoding")
                if isinstance(selected, str) and selected in ENCODINGS:
                    entry["selected_encoding"] = selected
                consumed = 0
                with closing(read_source(path, kind=kind, encoding=settings["encoding"], checkpoint=saved,
                                         checkpoint_requested=lambda: False)) as reader:
                    for record in reader:
                        if record.tipo == "controle":
                            if record.checkpoint.get("done") is not True:
                                raise _failure("invalid_reader_completion")
                            entry["status"] = "tail_complete"
                            break
                        entry["records_examined"] += 1
                        selected = record.checkpoint.get("encoding")
                        if isinstance(selected, str) and selected in ENCODINGS:
                            entry["selected_encoding"] = selected
                        consumed += len(_json(record.dados).encode("utf-8")) + len(record.conteudo or b"")
                        if entry["records_examined"] >= max_records or consumed >= max_mib * 1024**2:
                            entry["status"] = "window_checked"
                            break
                if _signature(path) != expected:
                    raise _failure("source_changed")
                if entry["status"] == "failed":
                    raise _failure("missing_reader_completion")
            except (OSError, ValueError, LookupError, sqlite3.Error) as error:
                entry["status"] = "failed"
                entry["worker_error"] = worker_error_details(error)
                reason = getattr(error, "reason", None)
                if type(error).__module__ == "leitor_dados.acervo_source_audit" and isinstance(reason, str):
                    entry["reason"] = reason
                byte_hex = _invalid_bytes(error)
                if byte_hex:
                    entry["invalid_byte_hex"] = byte_hex
                    entry["decode_position_scope"] = "decoder_buffer"
                selected = entry["worker_error"].get("selected_encoding")
                if selected is not None:
                    entry["selected_encoding"] = selected
            report["checked"] += 1
            report["failed"] += entry["status"] == "failed"
            report["windows"] += entry["status"] == "window_checked"
            report["completed_tails"] += entry["status"] == "tail_complete"
            report["sources"].append(entry)
            emit("text_source_checked", **entry)
        if _database_identity(database) != before:
            raise _failure("database_changed")
    report["status"] = "issues" if report["failed"] else "window_checked" if report["windows"] else "tails_complete"
    emit("text_check_complete", **report)
    return report
