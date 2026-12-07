"""Describe SQLite failures using trusted numeric constants, never record text."""
import sqlite3


_PRIMARY_NAMES = {}
for _suffix in (
    "OK ERROR INTERNAL PERM ABORT BUSY LOCKED NOMEM READONLY INTERRUPT IOERR "
    "CORRUPT NOTFOUND FULL CANTOPEN PROTOCOL EMPTY SCHEMA TOOBIG CONSTRAINT "
    "MISMATCH MISUSE NOLFS AUTH FORMAT RANGE NOTADB NOTICE WARNING ROW DONE"
).split():
    _name = "SQLITE_" + _suffix
    _number = getattr(sqlite3, _name, None)
    if type(_number) is int:
        _PRIMARY_NAMES[_number] = _name


def sqlite_error_details(error):
    """Return public diagnostic metadata without trusting exception messages.

    Extended result names are resolved from sqlite3 constants. An exception's
    arbitrary args, sqlite_errorname, SQL, filenames and trigger text are never
    formatted. Older Python versions without an error code get UNKNOWN.
    """
    code = getattr(error, "sqlite_errorcode", None)
    if type(code) is not int or not 0 <= code <= 0x7FFFFFFF:
        code = None
    primary = code & 0xFF if code is not None else None
    primary_name = _PRIMARY_NAMES.get(primary, "SQLITE_UNKNOWN")
    name = primary_name
    if code is not None and code != primary:
        names = sorted(key for key, value in vars(sqlite3).items()
                       if key.startswith(primary_name + "_")
                       and type(value) is int and value == code)
        name = names[0] if names else primary_name + "_EXTENDED"
    return {"sqlite_errorcode": code, "sqlite_errorname": name,
            "sqlite_primarycode": primary, "sqlite_primaryname": primary_name}
