"""Explicit UTF-8 decoding with strict CP1252 recovery of invalid UTF-8 bytes.

This is an opt-in interpretation of mixed legacy exports, not charset
detection. Valid UTF-8 sequences are decoded normally. Only bytes rejected by
UTF-8 are interpreted as CP1252, and undefined CP1252 bytes still fail. Encoding
text with this codec emits UTF-8; the original source bytes are never rewritten.
"""
from __future__ import annotations

import codecs
from encodings.utf_8 import IncrementalDecoder as _UTF8IncrementalDecoder
from encodings.utf_8 import IncrementalEncoder as _UTF8IncrementalEncoder


NAME = "utf-8-cp1252"
_ERROR_HANDLER = "leitor_dados_utf8_cp1252_strict_v1"


def _strict(errors):
    if errors != "strict":
        raise ValueError("utf-8-cp1252 exige errors='strict'; nenhum byte pode ser descartado.")


def _recover_invalid_utf8(error):
    if not isinstance(error, UnicodeDecodeError):
        raise TypeError("A recuperação mista aceita somente erros de decodificação UTF-8.")
    try:
        recovered = error.object[error.start:error.end].decode("cp1252", errors="strict")
    except UnicodeDecodeError:
        # Keep coordinates relative to the original decoder buffer. Re-raising
        # CP1252's exception would instead refer to a short temporary byte slice.
        raise UnicodeDecodeError(
            NAME, error.object, error.start, error.end,
            "invalid UTF-8 bytes are undefined in CP1252",
        ) from None
    return recovered, error.end


def encode(value, errors="strict"):
    _strict(errors)
    return codecs.utf_8_encode(value, "strict")


def decode(value, errors="strict"):
    _strict(errors)
    return codecs.utf_8_decode(value, _ERROR_HANDLER, True)


def _buffer_decode(value, errors, final):
    _strict(errors)
    return codecs.utf_8_decode(value, _ERROR_HANDLER, final)


class IncrementalDecoder(_UTF8IncrementalDecoder):
    """Retain UTF-8's buffered state, including TextIOWrapper seek cookies."""

    _buffer_decode = staticmethod(_buffer_decode)

    def __init__(self, errors="strict"):
        _strict(errors)
        super().__init__(errors="strict")


class IncrementalEncoder(_UTF8IncrementalEncoder):
    def __init__(self, errors="strict"):
        _strict(errors)
        super().__init__(errors="strict")

    def encode(self, value, final=False):
        _strict(self.errors)
        return super().encode(value, final=final)


def _lookup(name):
    if name != "utf_8_cp1252":
        return None
    return codecs.CodecInfo(
        name=NAME,
        encode=encode,
        decode=decode,
        incrementalencoder=IncrementalEncoder,
        incrementaldecoder=IncrementalDecoder,
    )


codecs.register_error(_ERROR_HANDLER, _recover_invalid_utf8)
codecs.register(_lookup)
