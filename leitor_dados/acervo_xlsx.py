"""Loss-aware XLSX rows for ACERVO, without changing the strict consolidator.

Valid text headers retain named records. Irregular first rows are data in a
positional sheet, and wider later rows are positional records rather than
truncated values. Empty physical rows are not data records. Formulas are never
evaluated, external links are not followed, and originals stay read-only.
"""
from contextlib import ExitStack, closing
from itertools import zip_longest

from .acervo_reader_errors import reader_error_details
from .acervo_types import AcervoReadError
from .xlsx_source import check_support, _value


MAX_COLUMNS = 16384


def _failure(message, reason, **position):
    failure = AcervoReadError(message)
    failure.details = reader_error_details(failure, reason=reason, **position)
    return failure


def _header(row):
    # Read-only workbooks can contain formatted empty cells after the labels.
    # Only trailing None cells are presentation padding, as in the strict reader.
    cells = list(row)
    while cells and cells[-1].value is None:
        cells.pop()
    if not cells or len(cells) > MAX_COLUMNS:
        return None
    labels = []
    for cell in cells:
        value = cell.value
        if (not isinstance(value, str) or not value or "\x00" in value
                or cell.data_type in {"f", "e"}):
            return None
        labels.append(value)
    return labels if len(set(labels)) == len(labels) else None


def _cell(cell, cached, *, sheet, row, column):
    if cell is not None and cell.data_type == "f":
        if not isinstance(cell.value, str):
            raise _failure("Formula especial XLSX nao suportada; fonte preservada.",
                           "special_formula_unsupported", sheet=sheet, row=row, column=column)
        return {"$excel_formula": cell.value, "cached": _value(cached)}
    return _value(cell)


def _values(row, saved, sheet_number, row_number):
    return [_cell(cell, saved[index], sheet=sheet_number, row=row_number, column=index + 1)
            for index, cell in enumerate(row)]


def _positional(row, saved, sheet_number, row_number):
    return {"$xlsx_posicional": True, "$linha_excel": row_number,
            "$valores": _values(row, saved, sheet_number, row_number)}


def iter_records(path):
    """Yield ``(sheet_name, data)`` without assuming every first row is a header."""
    load_workbook = check_support()
    try:
        with ExitStack() as stack:
            source_stream = stack.enter_context(path.open("rb"))
            cached_stream = stack.enter_context(path.open("rb"))
            workbook = stack.enter_context(closing(load_workbook(
                source_stream, read_only=True, data_only=False, keep_links=False)))
            cached = stack.enter_context(closing(load_workbook(
                cached_stream, read_only=True, data_only=True, keep_links=False)))
            for sheet_number, sheet in enumerate(workbook.worksheets, start=1):
                saved = cached[sheet.title]
                sheet.reset_dimensions()
                saved.reset_dimensions()
                first = True
                columns = None
                with closing(sheet.iter_rows()) as rows, closing(saved.iter_rows()) as values:
                    for number, pair in enumerate(zip_longest(rows, values), start=1):
                        row, saved_row = pair
                        if row is None or saved_row is None or len(row) != len(saved_row):
                            raise _failure("As leituras XLSX e do cache nao coincidem; fonte preservada.",
                                           "xlsx_cache_mismatch", sheet=sheet_number, row=number)
                        if len(row) > MAX_COLUMNS:
                            raise _failure("Linha XLSX excede 16384 campos; fonte preservada.",
                                           "invalid_value", sheet=sheet_number, row=number)
                        if not any(cell.value is not None for cell in row):
                            continue
                        if first:
                            first = False
                            columns = _header(row)
                            if columns is not None:
                                continue
                        if columns is None or any(cell.value is not None for cell in row[len(columns):]):
                            yield sheet.title, _positional(row, saved_row, sheet_number, number)
                            continue
                        record = {}
                        for index, label in enumerate(columns):
                            cell = row[index] if index < len(row) else None
                            saved_cell = saved_row[index] if index < len(saved_row) else None
                            record[label] = _cell(cell, saved_cell, sheet=sheet_number,
                                                  row=number, column=index + 1)
                        yield sheet.title, record
    except AcervoReadError:
        raise
    except Exception as error:
        # Library messages may contain cell contents. Preserve only bounded
        # technical coordinates/classifications in the worker-facing envelope.
        failure = AcervoReadError(f"Planilha XLSX ilegivel ({type(error).__name__}); fonte preservada.")
        failure.details = reader_error_details(error, reason="xlsx_unreadable")
        raise failure from error
