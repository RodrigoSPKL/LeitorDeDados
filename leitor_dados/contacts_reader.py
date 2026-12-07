"""Strict, restartable reader for the two pipe-delimited contact exports.

The checkpoint is an opaque ``TextIOWrapper.tell()`` cookie, stored as decimal
text rather than an SQLite integer. Calling ``readline`` through the CSV input
iterator keeps ``tell`` available even for quoted records spanning many lines.
"""
from __future__ import annotations

import codecs
import csv
import errno
import os
from pathlib import Path
import stat

from .catalog import MAX_ROW_BYTES, _CSV_LOCK
from .consolidate import ConsolidationError, _regular, _signature
from . import mixed_encoding as _mixed_encoding  # Register the explicit mixed codec.
from .source_encoding import detect


class ContactReadError(ValueError):
    """A source cannot be read without guessing or discarding data."""


def _decode_error(error):
    return (f"Falha de codificação {error.encoding}: byte {error.start} no bloco lido "
            "(posição começando em zero). Fontes preservadas.")


def _io_error(error):
    code = error.errno
    name = errno.errorcode.get(code, "desconhecido")
    return f"Falha de acesso ou leitura do CSV: errno {code} ({name}). Fontes preservadas."


class _RecordLines:
    def __init__(self, stream):
        self.stream = stream
        self.record_bytes = 0

    def __iter__(self):
        return self

    def __next__(self):
        line = self.stream.readline(MAX_ROW_BYTES + 1)
        if not line:
            raise StopIteration
        self.record_bytes += len(line.encode("utf-8"))
        if self.record_bytes > MAX_ROW_BYTES:
            raise ContactReadError("Registro CSV excede 4 MiB; fontes preservadas.")
        if "\x00" in line:
            raise ContactReadError("CSV contém NUL; confira o formato e a codificação.")
        return line


def _descriptor_signature(stream):
    value = os.fstat(stream.fileno())
    if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1:
        raise ContactReadError("A origem deve ser um arquivo regular, sem links.")
    return [value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns]


class ContactReader:
    """Read exact TEXT values and expose a checkpoint after each logical record.

    ``signature`` is ``[device, inode, size, mtime_ns]``. A saved cookie is valid
    only with the same signature, resolved encoding and parser settings; the
    importer persists those together. The original file is opened read-only.
    """

    def __init__(self, path, expected_columns, encoding="auto", resume_cookie=None):
        self.path = Path(path)
        self.expected_columns = tuple(expected_columns)
        self.encoding = encoding
        self.resume_cookie = resume_cookie
        self.header = None
        self.signature = None
        self.cookie = "0"
        self._stream = None
        self._lines = None
        self._reader = None
        self._old_field_limit = None
        self._locked = False
        self._entered = False
        self._at_end = False

    def __enter__(self):
        if self._entered:
            raise ContactReadError("O leitor CSV já está aberto.")
        if (not self.expected_columns
                or any(not isinstance(value, str) or not value for value in self.expected_columns)
                or len(set(self.expected_columns)) != len(self.expected_columns)):
            raise ContactReadError("Cabeçalho esperado inválido.")
        try:
            _regular(self.path)
            before = _signature(self.path)
            if not isinstance(self.encoding, str) or not self.encoding:
                raise ContactReadError("Codificação inválida.")
            self.encoding = detect(self.path) if self.encoding == "auto" else codecs.lookup(self.encoding).name
            _regular(self.path)
            if _signature(self.path) != before:
                raise ContactReadError("A fonte mudou durante a conferência de codificação.")
            self._stream = self.path.open("r", encoding=self.encoding, errors="strict", newline="")
            self.signature = _descriptor_signature(self._stream)
            if self.signature != before or _signature(self.path) != before:
                raise ContactReadError("A fonte mudou antes de iniciar a leitura.")

            # csv.field_size_limit is process-global. Use the same lock as the
            # existing CSV catalog so independent imports cannot change it here.
            _CSV_LOCK.acquire()
            self._locked = True
            self._old_field_limit = csv.field_size_limit(MAX_ROW_BYTES)
            self._reset_parser()
            header = self._next_values()
            if header is None:
                raise ContactReadError("CSV vazio; cabeçalho ausente.")
            self.header = tuple(header)
            if self.header != self.expected_columns:
                raise ContactReadError("Cabeçalho CSV diferente do formato esperado; confira nomes e ordem das colunas.")
            self.cookie = str(self._stream.tell())
            if self.resume_cookie is not None:
                cookie = self.resume_cookie
                if (not isinstance(cookie, str) or not cookie
                        or len(cookie) > 1024 or any(char not in "0123456789" for char in cookie)):
                    raise ContactReadError("Checkpoint CSV inválido.")
                offset = int(cookie)
                if offset == 0:
                    raise ContactReadError("Checkpoint CSV não pode apontar para o cabeçalho.")
                self._stream.seek(offset)
                if self._stream.buffer.tell() > self.signature[2]:
                    raise ContactReadError("Checkpoint CSV está fora do arquivo de origem.")
                self.cookie = str(self._stream.tell())
                self._reset_parser()
            self._entered = True
            return self
        except ContactReadError:
            self._close()
            raise
        except ConsolidationError as error:
            self._close()
            raise ContactReadError(str(error)) from None
        except UnicodeDecodeError as error:
            self._close()
            raise ContactReadError(_decode_error(error)) from None
        except OSError as error:
            self._close()
            raise ContactReadError(_io_error(error)) from None
        except LookupError:
            self._close()
            raise ContactReadError("Codificação desconhecida; confira a opção encoding. Fontes preservadas.") from None
        except csv.Error:
            self._close()
            raise ContactReadError("Falha ao ler o cabeçalho CSV; confira aspas e limite de campos. Fontes preservadas.") from None
        except (UnicodeError, OverflowError, ValueError):
            self._close()
            raise ContactReadError("Não foi possível abrir o CSV; confira arquivo, codificação e checkpoint. Fontes preservadas.") from None
        except BaseException:
            self._close()
            raise

    def _reset_parser(self):
        self._lines = _RecordLines(self._stream)
        self._reader = csv.reader(self._lines, delimiter="|", strict=True)
        self._at_end = False

    def _next_values(self):
        self._lines.record_bytes = 0
        try:
            return next(self._reader)
        except StopIteration:
            return None

    def __iter__(self):
        return self

    def __next__(self):
        if not self._entered or self._stream is None:
            raise ContactReadError("Abra o leitor CSV antes de ler registros.")
        if self._at_end:
            raise StopIteration
        try:
            values = self._next_values()
            self.cookie = str(self._stream.tell())
            if values is None:
                self._at_end = True
                self.assert_unchanged()
                raise StopIteration
            if len(values) != len(self.expected_columns):
                raise ContactReadError(
                    f"Registro CSV com {len(values)} colunas; esperado {len(self.expected_columns)}. "
                    "Nenhuma linha foi descartada; fontes preservadas."
                )
            return values, self.cookie
        except UnicodeDecodeError as error:
            raise ContactReadError(_decode_error(error)) from None
        except OSError as error:
            raise ContactReadError(_io_error(error)) from None
        except (UnicodeError, csv.Error, OverflowError):
            raise ContactReadError("Falha ao ler CSV; confira codificação, aspas e integridade. Fontes preservadas.") from None

    def assert_unchanged(self):
        if self._stream is None or self.signature is None:
            raise ContactReadError("O leitor CSV não está aberto.")
        try:
            _regular(self.path)
            if (_signature(self.path) != self.signature
                    or _descriptor_signature(self._stream) != self.signature):
                raise ContactReadError("A fonte mudou durante a importação; fontes preservadas.")
        except (ConsolidationError, OSError):
            raise ContactReadError("A origem mudou ou ficou indisponível durante a importação.") from None

    def _close(self):
        if self._stream is not None:
            self._stream.close()
            self._stream = None
        if self._locked:
            try:
                csv.field_size_limit(self._old_field_limit)
            finally:
                self._locked = False
                _CSV_LOCK.release()
        self._entered = False

    def __exit__(self, exc_type, exc_value, traceback):
        self._close()
        return False
