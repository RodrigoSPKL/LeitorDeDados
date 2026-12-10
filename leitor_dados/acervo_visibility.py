"""One visibility rule for complete archive text, independent of previews."""
import json


CLEANUP_POLICY = "2"


# Match ECMAScript trim()/\s, not Python's broader str.isspace(). In particular,
# JS includes U+FEFF and excludes U+0085 and the U+001C..U+001F controls.
# https://tc39.es/ecma262/multipage/ecmascript-language-lexical-grammar.html#sec-white-space
_JS_WHITESPACE = (
    "\t\v\f \n\r\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
    "\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)
_SPACES = frozenset(_JS_WHITESPACE)
_SEPARATORS = frozenset(("\u2014", "\u00b7"))
_TITLES = frozenset(("Legal Entity Data - Basic", "01 - Dados de Pessoa Física - Básico"))


def _invalid_constant(_value):
    raise ValueError("Nonstandard JSON constant")


def hidden_text_reason(data_text, binary_bytes=0, *, text_truncated=False):
    """Return an auxiliary text reason, preserving all other representations.

    Only a complete JSON object whose sole key is ``texto`` can be hidden.
    This takes full stored text, with no preview-size cutoff. Attachments with
    no textual JSON, including empty binary attachments, remain visible.
    """
    if text_truncated or binary_bytes or not isinstance(data_text, str):
        return None
    # The ASCII key may be escaped as e.g. t\u0065xto. Reject obvious unrelated
    # JSON cheaply without excluding that valid representation.
    if '"texto"' not in data_text and "\\u" not in data_text:
        return None
    try:
        data = json.loads(data_text, parse_constant=_invalid_constant)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or len(data) != 1 or not isinstance(data.get("texto"), str):
        return None
    value = data["texto"]
    if value == "":
        return "empty"
    text = value.strip(_JS_WHITESPACE)
    if text in _TITLES:
        return "title"
    count = 0
    for character in text:
        if character in _SEPARATORS:
            count += 1
        elif character not in _SPACES:
            return None
    return "separator" if count >= 3 else None


def _unique_object(pairs):
    # A deletion decision must not reinterpret ambiguous duplicate fields.
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate descriptor field")
        result[key] = value
    return result


def single_binary_descriptor(data_text, binary_bytes=0, *, record_type=None,
                             text_truncated=False):
    """Recognize a complete, typed block descriptor, without deciding source size.

    The payload length must agree with its two-field JSON descriptor. This
    alone never means a source is disposable: the caller must also establish
    that it contains exactly one record.
    """
    if (text_truncated or record_type != "arquivo_bloco"
            or type(binary_bytes) is not int or binary_bytes < 0
            or not isinstance(data_text, str)):
        return False
    if '"bloco"' not in data_text and "\\u" not in data_text:
        return False
    try:
        data = json.loads(data_text, parse_constant=_invalid_constant,
                          object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        return False
    return (isinstance(data, dict) and set(data) == {"bloco", "bytes"}
            and type(data["bloco"]) is int and data["bloco"] == 1
            and type(data["bytes"]) is int and data["bytes"] == binary_bytes)


def hidden_record_reason(data_text, binary_bytes=0, *, source_rows=None,
                         source_format=None, ordinal=None, has_binary=False,
                         record_type=None, text_truncated=False):
    """Apply the shared text rules and the one-record binary-source rule.

    Additional source context is required for binary removal. Merely having a
    similar JSON value in a tabular row or a multi-block source is insufficient.
    """
    reason = hidden_text_reason(data_text, binary_bytes, text_truncated=text_truncated)
    if reason is not None:
        return reason
    if (type(source_rows) is int and source_rows == 1 and source_format == "binary"
            and type(ordinal) is int and ordinal == 1 and has_binary is True
            and single_binary_descriptor(data_text, binary_bytes, record_type=record_type,
                                         text_truncated=text_truncated)):
        return "single_binary"
    return None
