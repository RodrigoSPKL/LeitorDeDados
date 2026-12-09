"""Contain native Excel reader failures without sharing the output database."""
from __future__ import annotations

import json
from pathlib import Path
import signal
import struct
import subprocess
import sys
import tempfile

from .acervo_types import AcervoReadError, SourceRecord
from .acervo_reader_errors import sanitize_worker_error


MAX_REQUEST_BYTES = 64 * 1024
MAX_FRAME_BYTES = 32 * 1024**2
MAX_ERROR_LINE_BYTES = 2048


def _command():
    return [sys.executable, "-X", "faulthandler", "-u", str(Path(__file__).with_name("acervo_worker.py").resolve())]


def _tail(stream):
    stream.flush()
    stream.seek(0, 2)
    stream.seek(max(0, stream.tell() - 4096))
    value = stream.read(4096).decode("utf-8", errors="replace")
    return "".join(char if char in "\n\t" or ord(char) >= 32 and ord(char) != 127 else "?" for char in value).strip()


def _head_tail(stream):
    """Opt-in private capture: keep the crash's first frames as well as its end."""
    stream.flush()
    stream.seek(0, 2)
    size = stream.tell()
    stream.seek(0)
    raw = stream.read(8192 if size <= 8192 else 4096)
    if size > 8192:
        stream.seek(-4096, 2)
        raw += b"\n[diagnostic middle omitted]\n" + stream.read(4096)
    value = raw.decode("utf-8", errors="replace")
    return ("".join(char if char in "\n\t" or ord(char) >= 32 and ord(char) != 127 else "?"
                    for char in value).strip(), size, size > 8192)


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate_key")
        value[key] = item
    return value


def _structured_worker_error(stream):
    """Parse only a bounded final JSON line, never traceback text or messages."""
    stream.flush()
    stream.seek(0, 2)
    stream.seek(max(0, stream.tell() - 4096))
    lines = stream.read(4096).split(b"\n")
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines or not 0 < len(lines[-1]) <= MAX_ERROR_LINE_BYTES:
        return None
    try:
        value = json.loads(lines[-1].decode("utf-8"), object_pairs_hook=_unique_object)
        if not isinstance(value, dict) or set(value) != {"worker_error"}:
            return None
        return sanitize_worker_error(value["worker_error"])
    except (ValueError, UnicodeError, RecursionError, TypeError):
        return None


def _failure(message, process, diagnostics, *, kind="xlsx", protocol=None, diagnostic_head_tail=False):
    details = {"worker": kind, "child_exit_code": process.returncode}
    if process.returncode is not None and process.returncode < 0:
        number = -process.returncode
        details["signal"] = number
        try:
            details["signal_name"] = signal.Signals(number).name
        except ValueError:
            pass
    if diagnostic_head_tail:
        diagnostic, size, truncated = _head_tail(diagnostics)
        details.update(diagnostic_bytes=size, diagnostic_truncated=truncated,
                       diagnostic_layout="head_tail" if truncated else "complete")
    else:
        diagnostic = _tail(diagnostics)
    if diagnostic:
        details["diagnostic"] = diagnostic
    worker_error = _structured_worker_error(diagnostics)
    if worker_error is not None:
        details["worker_error"] = worker_error
    if protocol:
        details["protocol_error"] = protocol
    error = AcervoReadError(message)
    error.details = details
    return error


def _stop(process):
    try:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        # A process stuck in uninterruptible kernel I/O can retain a pending
        # kill. Do not replace the original reader error or KeyboardInterrupt.
        return False
    return True


def _read_exact(stream, count):
    chunks = []
    remaining = count
    while remaining:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _record(payload, kind="xlsx"):
    try:
        value = json.loads(payload)
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError("invalid_json") from None
    if (not isinstance(value, dict) or set(value) != {"tabela", "tipo", "dados", "conteudo", "checkpoint"}
            or not isinstance(value["tabela"], str) or not isinstance(value["tipo"], str)
            or value["conteudo"] is not None or not isinstance(value["checkpoint"], dict)
            or value["checkpoint"].get("kind") != kind
            or type(value["checkpoint"].get("ordinal", 0)) is not int
            or value["checkpoint"].get("ordinal", 0) < 0
            or type(value["checkpoint"].get("done", False)) is not bool):
        raise ValueError("invalid_record")
    if kind == "xls" and any(type(value["checkpoint"].get(key)) is not int
                             or value["checkpoint"][key] < 0 for key in ("sheet", "row")):
        raise ValueError("invalid_xls_position")
    if value["tipo"] == "controle":
        if value["dados"] is not None or not value["checkpoint"].get("done"):
            raise ValueError("invalid_completion")
    elif (value["tipo"] != ("xls" if kind == "xls" else "registro")
          or value["checkpoint"].get("done") or not isinstance(value["dados"], dict)):
        raise ValueError("invalid_record_kind")
    return SourceRecord(value["tabela"], value["tipo"], value["dados"], None, value["checkpoint"])


def isolated_source(path, *, kind="xlsx", encoding="auto", checkpoint=None, xml_backend="default",
                    diagnostic_head_tail=False):
    """Yield complete framed records; release final completion only after exit 0.

    The child receives only a source path/parser checkpoint. It never receives
    the destination database path or a database handle. Committed prefixes can
    be resumed if its native parser dies after producing earlier valid records.
    """
    if kind not in ("xlsx", "xls") or not isinstance(encoding, str) or not encoding:
        raise AcervoReadError("O leitor isolado aceita somente XLS/XLSX com codificacao valida.")
    if xml_backend not in ("default", "python"):
        raise AcervoReadError("Backend XML de diagnostico invalido.")
    if type(diagnostic_head_tail) is not bool:
        raise AcervoReadError("Opcao de diagnostico Excel invalida.")
    if checkpoint is not None and not isinstance(checkpoint, dict):
        raise AcervoReadError("Checkpoint Excel invalido para o leitor isolado.")
    if checkpoint and checkpoint.get("kind", kind) != kind:
        raise AcervoReadError("Checkpoint pertence a outro formato de leitor.")
    ordinal = (checkpoint or {}).get("ordinal", 0)
    if type(ordinal) is not int or ordinal < 0:
        raise AcervoReadError("Contador de registros Excel invalido no checkpoint.")
    if kind == "xls" and checkpoint and any(type(checkpoint.get(key)) is not int or checkpoint[key] < 0
                                            for key in ("sheet", "row")):
        raise AcervoReadError("Posicao XLS invalida no checkpoint.")
    request_data = {"path": str(Path(path).absolute()), "kind": kind, "encoding": encoding,
                    "checkpoint": checkpoint}
    if xml_backend != "default":
        request_data["xml_backend"] = xml_backend
    request = json.dumps(request_data, ensure_ascii=True, allow_nan=False).encode("ascii") + b"\n"
    if len(request) > MAX_REQUEST_BYTES:
        raise AcervoReadError("Pedido do leitor Excel excede o limite; fonte preservada.")
    with tempfile.TemporaryFile() as diagnostics:
        process = subprocess.Popen(_command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=diagnostics,
                                   close_fds=True)
        completion = None
        protocol_error = None
        try:
            try:
                process.stdin.write(request)
                process.stdin.close()
            except BrokenPipeError:
                process.wait()
                raise _failure("O leitor Excel encerrou antes de receber o pedido; fonte preservada.",
                               process, diagnostics, kind=kind, diagnostic_head_tail=diagnostic_head_tail) from None
            while True:
                prefix = _read_exact(process.stdout, 4)
                if not prefix:
                    break
                if completion is not None:
                    protocol_error = "data_after_completion"
                    break
                if len(prefix) != 4:
                    protocol_error = "truncated_length"
                    break
                length = struct.unpack(">I", prefix)[0]
                if not 0 < length <= MAX_FRAME_BYTES:
                    protocol_error = "frame_size"
                    break
                payload = _read_exact(process.stdout, length)
                if len(payload) != length:
                    protocol_error = "truncated_payload"
                    break
                try:
                    record = _record(payload, kind)
                except ValueError as error:
                    protocol_error = str(error)
                    break
                if record.tipo == "controle":
                    if record.checkpoint.get("ordinal", 0) != ordinal:
                        protocol_error = "completion_ordinal"
                        break
                    completion = record
                else:
                    if record.checkpoint.get("ordinal", 0) != ordinal + 1:
                        protocol_error = "record_ordinal"
                        break
                    ordinal += 1
                    yield record
            if protocol_error:
                # A malformed or oversized frame is not drained into memory.
                _stop(process)
            else:
                process.wait()
            if (process.returncode != 0 or protocol_error or completion is None
                    or _structured_worker_error(diagnostics) is not None):
                raise _failure("O leitor Excel falhou; fonte e lotes confirmados preservados.", process, diagnostics,
                               kind=kind, protocol=protocol_error or ("missing_completion" if completion is None else None),
                               diagnostic_head_tail=diagnostic_head_tail)
            yield completion
        finally:
            _stop(process)
            if process.stdin is not None and not process.stdin.closed:
                process.stdin.close()
            if process.stdout is not None:
                process.stdout.close()
