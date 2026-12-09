"""Bounded reader error codes and coordinates; never exception arguments."""
from __future__ import annotations

import csv
import zipfile


EXCEPTIONS = frozenset({
    "Exception", "AcervoReadError", "ConsolidationError", "CatalogError",
    "ValueError", "TypeError", "IndexError", "KeyError", "OverflowError",
    "RecursionError", "MemoryError", "RuntimeError", "NotImplementedError",
    "ImportError", "ModuleNotFoundError", "LookupError", "OSError",
    "FileNotFoundError", "PermissionError", "UnicodeError", "UnicodeDecodeError",
    "UnicodeEncodeError", "Error", "XLRDError", "XLDateError", "XLDateAmbiguous",
    "XLDateNegative", "XLDateTooLarge", "BadZipFile", "LargeZipFile",
    "InvalidFileException", "ParseError", "XMLSyntaxError", "ExpatError",
    "DTDForbidden", "EntitiesForbidden", "ExternalReferenceForbidden", "InvalidOperation",
})
REASONS = frozenset({
    "missing_dependency", "xml_protection_disabled", "xml_backend_unavailable", "unsupported_cell_type",
    "xlsx_cache_mismatch", "xlsx_header_not_text", "xlsx_header_invalid",
    "row_exceeds_header", "special_formula_unsupported", "xlsx_unreadable",
    "legacy_unreadable", "xls_diagnostics_present", "xls_on_demand_not_supported", "unicode_decode_error",
    "unicode_encode_error", "csv_invalid", "os_error", "xml_invalid", "zip_invalid",
    "xml_security_rejection", "invalid_value", "worker_exception",
    "invalid_worker_request", "worker_request_limit", "worker_ordinal_invalid",
    "binary_transport_unsupported", "worker_frame_limit",
})
ENCODINGS = frozenset({"ascii", "utf-8", "utf-8-sig", "utf-16", "utf-16-le",
                       "utf-16-be", "utf-32", "utf-32-le", "utf-32-be", "cp1252",
                       "iso8859-1", "latin-1", "charmap", "utf-8-cp1252"})
ZIP_REASONS = frozenset({"crc_mismatch", "invalid_zip"})
CSV_REASONS = frozenset({"unexpected_end", "quote_syntax", "field_limit", "newline_unquoted", "other"})
COORDINATES = frozenset({"decode_start", "decode_end", "xml_line", "xml_column",
                         "sheet", "row", "column"})
FIELDS = frozenset({"exception", "cause", "reason", "errno", "encoding", "selected_encoding",
                    "zip_reason", "csv_reason"}) | COORDINATES


def sanitize_worker_error(value):
    """Validate the entire public envelope, dropping malformed/unknown payloads."""
    if not isinstance(value, dict) or not value or not set(value) <= FIELDS:
        return None
    if not isinstance(value.get("exception"), str) or value["exception"] not in EXCEPTIONS:
        return None
    output = {}
    for key, item in value.items():
        if key in ("exception", "cause"):
            valid = isinstance(item, str) and item in EXCEPTIONS
        elif key == "reason":
            valid = isinstance(item, str) and item in REASONS
        elif key in ("encoding", "selected_encoding"):
            valid = isinstance(item, str) and item in ENCODINGS
        elif key == "zip_reason":
            valid = isinstance(item, str) and item in ZIP_REASONS
        elif key == "csv_reason":
            valid = isinstance(item, str) and item in CSV_REASONS
        else:
            valid = type(item) is int and 0 <= item <= (2**31 - 1 if key == "errno" else 2**63 - 1)
        if not valid:
            return None
        output[key] = item
    return output


def _name(error):
    name = type(error).__name__
    return name if name in EXCEPTIONS else "Exception"


def reader_error_details(error, *, reason=None, **coordinates):
    """Describe a local exception using trusted classifications and numbers."""
    output = {"exception": _name(error)}
    details = getattr(error, "details", None)
    if isinstance(details, dict):
        # Reader wrappers can carry already bounded technical context.
        for key, value in details.items():
            if key in FIELDS and key != "exception":
                candidate = {**output, key: value}
                if sanitize_worker_error(candidate):
                    output[key] = value
    if isinstance(reason, str) and reason in REASONS:
        output["reason"] = reason
    if isinstance(error, UnicodeDecodeError):
        output.update(reason="unicode_decode_error", decode_start=error.start, decode_end=error.end)
        encoding = error.encoding.lower().replace("_", "-")
        if encoding in ENCODINGS:
            output["encoding"] = encoding
    elif isinstance(error, UnicodeEncodeError):
        output.update(reason="unicode_encode_error", decode_start=error.start, decode_end=error.end)
        encoding = error.encoding.lower().replace("_", "-")
        if encoding in ENCODINGS:
            output["encoding"] = encoding
    elif isinstance(error, OSError):
        output.setdefault("reason", "os_error")
        if type(error.errno) is int and 0 <= error.errno <= 2**31 - 1:
            output["errno"] = error.errno
    elif isinstance(error, csv.Error):
        output.setdefault("reason", "csv_invalid")
        message = str(error)
        output["csv_reason"] = ("unexpected_end" if message == "unexpected end of data" else
                                "field_limit" if message.startswith("field larger than field limit (") else
                                "quote_syntax" if message in {f"'{delimiter}' expected after '\"'"
                                                              for delimiter in ",;\t|"} else
                                "newline_unquoted" if message.startswith("new-line character seen in unquoted field")
                                else "other")
    elif isinstance(error, zipfile.BadZipFile):
        output.setdefault("reason", "zip_invalid")
        output["zip_reason"] = "crc_mismatch" if str(error).startswith("Bad CRC-32") else "invalid_zip"
    elif isinstance(error, ImportError):
        output.setdefault("reason", "missing_dependency")
    elif type(error).__name__ in {"ParseError", "XMLSyntaxError", "ExpatError"}:
        output.setdefault("reason", "xml_invalid")
        position = getattr(error, "position", None)
        if isinstance(position, tuple) and len(position) == 2:
            coordinates.update(xml_line=position[0], xml_column=position[1])
    elif type(error).__name__ in {"DTDForbidden", "EntitiesForbidden", "ExternalReferenceForbidden"}:
        output.setdefault("reason", "xml_security_rejection")
    output.setdefault("reason", "worker_exception")
    for key, value in coordinates.items():
        if key in COORDINATES and type(value) is int and 0 <= value <= 2**63 - 1:
            output[key] = value
    return sanitize_worker_error(output) or {"exception": _name(error), "reason": "worker_exception"}


def worker_error_details(error):
    """Retain a bounded underlying cause through privacy-preserving wrappers."""
    result = reader_error_details(error)
    current, seen = error, {id(error)}
    for _ in range(5):
        underlying = current.__cause__ or current.__context__
        if underlying is None or id(underlying) in seen:
            break
        seen.add(id(underlying))
        result["cause"] = _name(underlying)
        inner = reader_error_details(underlying)
        for key, value in inner.items():
            if key not in ("exception", "reason", "cause"):
                result.setdefault(key, value)
        if result.get("reason") == "worker_exception":
            result["reason"] = inner["reason"]
        current = underlying
    return sanitize_worker_error(result) or {"exception": _name(error), "reason": "worker_exception"}
