"""Warm bounded SQLite windows for an already running descending Linux reader.

Only file reads and process metadata reads are performed. This does not change
SQLite settings, databases, checkpoints, mounts, or kernel cache configuration.
"""
from __future__ import annotations

import argparse
from collections import deque
import errno
import json
import math
import os
from pathlib import Path
import platform
import stat
import sys
import time


PROC_ROOT = Path("/proc")
MIB = 1024**2


class PrefetchError(ValueError):
    pass


def parse_syscall(text):
    """Return x86_64 pread64's fd/count/offset, never buffer addresses."""
    fields = text.split()
    if len(fields) < 5:
        return None
    try:
        number, descriptor, count, offset = (int(fields[index], 0) for index in (0, 1, 3, 4))
    except ValueError:
        return None
    if number != 17 or descriptor < 0 or count <= 0 or offset < 0:
        return None
    return descriptor, count, offset


def window_ranges(offset, size, window):
    """Current aligned window first, then at most one preceding window."""
    if offset < 0 or size <= 0 or window <= 0 or offset >= size:
        return []
    start = offset // window * window
    result = [(start, min(start + window, size))]
    if start:
        result.append((max(0, start - window), start))
    return result


def process_start(pid):
    text = (PROC_ROOT / str(pid) / "stat").read_bytes()
    # A process name may itself contain spaces and ')'. Fields after the final
    # ')' start at field 3; starttime is field 22 (index 19 in this suffix).
    _prefix, separator, suffix = text.rpartition(b")")
    fields = suffix.split()
    if not separator or len(fields) < 20 or not fields[19].isdigit():
        raise PrefetchError("Metadados de identidade do processo invalidos.")
    return fields[19].decode("ascii")


def _read_rchar(pid):
    for line in (PROC_ROOT / str(pid) / "io").read_text(encoding="ascii").splitlines():
        if line.startswith("rchar:"):
            value = line.partition(":")[2].strip()
            if value.isdigit():
                return int(value)
            break
    raise PrefetchError("Contador de leitura do processo indisponivel.")


def _read_sample(pid, identity):
    sample = parse_syscall((PROC_ROOT / str(pid) / "syscall").read_text(encoding="ascii"))
    if sample is None:
        return None
    try:
        target = os.stat(PROC_ROOT / str(pid) / "fd" / str(sample[0]))
    except FileNotFoundError:
        return None  # The sampled descriptor may have closed meanwhile.
    if (target.st_dev, target.st_ino) != identity[:2] or not stat.S_ISREG(target.st_mode):
        return None
    return sample


def _identity(value):
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns


def _unchanged(descriptor, database, identity):
    try:
        return (_identity(os.fstat(descriptor)) == identity
                and _identity(os.stat(database, follow_symlinks=False)) == identity)
    except FileNotFoundError:
        return False


def _supported_platform():
    return sys.platform == "linux" and platform.machine().lower() in {"x86_64", "amd64"}


def _process_reason(pid, original_start):
    try:
        return "process_changed" if process_start(pid) != original_start else None
    except FileNotFoundError:
        return "process_ended"


def prefetch(pid, database, seconds=60, window_mib=16, progress=None, *, stop_event=None):
    """Read bounded windows ahead of descending target reads; return metrics.

    An optional Event-compatible cancellation flag interrupts polling waits and
    prevents new window reads. An already-running OS read cannot be interrupted.
    """
    if not _supported_platform():
        raise PrefetchError("Este auxiliar exige Linux x86_64.")
    if type(pid) is not int or pid <= 0:
        raise PrefetchError("PID precisa ser um inteiro positivo.")
    if (type(seconds) not in (int, float) or not math.isfinite(seconds)
            or not 0 < seconds <= 3600):
        raise PrefetchError("seconds precisa ser maior que zero e no maximo 3600.")
    if type(window_mib) is not int or not 4 <= window_mib <= 64:
        raise PrefetchError("window-mib precisa estar entre 4 e 64.")
    if progress is not None and not callable(progress):
        raise PrefetchError("Callback de progresso invalido.")
    if stop_event is not None and (not callable(getattr(stop_event, "is_set", None))
                                   or not callable(getattr(stop_event, "wait", None))):
        raise PrefetchError("Evento de cancelamento invalido.")
    descriptor = None
    try:
        original_start = process_start(pid)
        descriptor = os.open(database, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
        source = os.fstat(descriptor)
        if not stat.S_ISREG(source.st_mode) or source.st_size < 100:
            raise PrefetchError("O banco precisa ser um arquivo SQLite regular.")
        identity = _identity(source)
        if os.pread(descriptor, 16, 0) != b"SQLite format 3\0":
            raise PrefetchError("O arquivo nao contem um cabecalho SQLite valido.")
        baseline = last_rchar = _read_rchar(pid)
        started = last_report = time.monotonic()
        deadline = started + seconds
        prefetched = 0
        previous = None
        descending, forward_steps = False, 0
        warmed = deque(maxlen=8)
        reason = None

        def report(stage, stop_reason=None):
            nonlocal last_rchar, last_report
            if stage != "prefetch_starting" and _process_reason(pid, original_start) is None:
                try:
                    last_rchar = _read_rchar(pid)
                except FileNotFoundError:
                    pass
            last_report = time.monotonic()
            elapsed = max(0, last_report - started)
            delta = max(0, last_rchar - baseline)
            event = {"stage": stage, "elapsed_seconds": round(elapsed, 3),
                     "importer_rchar_baseline": baseline, "importer_read_chars": delta,
                     "importer_read_chars_per_second": round(delta / max(elapsed, 0.001), 1),
                     "importer_mib_per_second": round(delta / max(elapsed, 0.001) / MIB, 3),
                     "prefetched_bytes": prefetched, "descending_confirmed": descending}
            if stop_reason is not None:
                event["reason"] = stop_reason
            if progress is not None:
                progress(event)
            return event

        report("prefetch_starting")
        while reason is None:
            if stop_event is not None and stop_event.is_set():
                reason = "cancelled"
                break
            if time.monotonic() >= deadline:
                reason = "deadline"
                break
            reason = _process_reason(pid, original_start)
            if reason is not None:
                break
            try:
                sample = _read_sample(pid, identity)
            except FileNotFoundError:
                reason = "process_ended"
                break
            if not _unchanged(descriptor, database, identity):
                reason = "database_changed"
                break
            if sample is not None:
                offset = sample[2]
                if previous is not None and offset != previous:
                    if offset < previous:
                        descending, forward_steps = True, 0
                    else:
                        forward_steps += 1
                        if forward_steps >= 3:
                            reason = "forward_scan"
                            break
                previous = offset
                if descending:
                    for start, end in window_ranges(offset, identity[2], window_mib * MIB):
                        if start in warmed:
                            continue
                        position = start
                        while position < end:
                            if stop_event is not None and stop_event.is_set():
                                reason = "cancelled"
                                break
                            if time.monotonic() >= deadline:
                                reason = "deadline"
                                break
                            reason = _process_reason(pid, original_start)
                            if reason is not None:
                                break
                            if not _unchanged(descriptor, database, identity):
                                reason = "database_changed"
                                break
                            if stop_event is not None and stop_event.is_set():
                                reason = "cancelled"
                                break
                            block = os.pread(descriptor, min(MIB, end - position), position)
                            if not block:
                                raise PrefetchError("Leitura interrompida antes do fim da janela; auxiliar encerrado.")
                            position += len(block)
                            prefetched += len(block)
                            if time.monotonic() - last_report >= 10:
                                report("prefetch_progress")
                        if reason is not None:
                            break
                        warmed.append(start)
            if time.monotonic() - last_report >= 10:
                report("prefetch_progress")
            if reason is None:
                delay = min(0.05, max(0, deadline - time.monotonic()))
                if stop_event is None:
                    time.sleep(delay)
                else:
                    stop_event.wait(delay)
        return report("prefetch_complete", reason)
    except OSError as error:
        name = errno.errorcode.get(error.errno, "desconhecido")
        raise PrefetchError(f"Falha de acesso/leitura: errno {error.errno} ({name}).") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pid", required=True, type=int)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--seconds", type=float, default=60,
                        help="Duracao maxima em segundos (ate 3600); padrao: teste de 60 segundos.")
    parser.add_argument("--window-mib", type=int, default=16)
    args = parser.parse_args(argv)
    try:
        prefetch(args.pid, args.database, seconds=args.seconds, window_mib=args.window_mib,
                 progress=lambda event: print(json.dumps(event, ensure_ascii=True), flush=True))
    except KeyboardInterrupt:
        return 130
    except PrefetchError as error:
        print(f"Erro: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
