"""Optional XLSX reader. Never evaluates formulas or modifies the workbook."""
from contextlib import ExitStack, closing
from datetime import date, datetime, time, timedelta
from itertools import zip_longest

from .consolidate import ConsolidationError, _header
from .acervo_reader_errors import reader_error_details


def _failure(message, reason, **position):
    error = ConsolidationError(message)
    error.details = reader_error_details(error, reason=reason, **position)
    return error


def check_support():
    try:
        import defusedxml  # noqa: F401 -- required before accepting any Excel source
        from openpyxl import load_workbook
        from openpyxl.xml.functions import DEFUSEDXML
    except ImportError:
        raise _failure(
            "Para ler .xlsx, instale requirements-excel.txt no ambiente virtual do projeto "
            "e execute com o Python desse ambiente. Nenhuma fonte foi apagada.", "missing_dependency") from None
    if not DEFUSEDXML:
        raise _failure("A proteção XML do leitor Excel está desativada; confira OPENPYXL_DEFUSEDXML.",
                       "xml_protection_disabled")
    return load_workbook


def _value(cell):
    if cell is None:
        return None
    value = cell.value
    if cell.data_type == "e":
        return {"$excel_error": value}
    if isinstance(value, datetime):
        return {"$excel_datetime": value.isoformat()}
    if isinstance(value, date):
        return {"$excel_date": value.isoformat()}
    if isinstance(value, time):
        return {"$excel_time": value.isoformat()}
    if isinstance(value, timedelta):
        return {"$excel_duration_seconds": value.total_seconds()}
    if value is not None and not isinstance(value, (str, int, float, bool)):
        raise _failure("Tipo de célula Excel não suportado; exporte essa aba para CSV.", "unsupported_cell_type")
    return value


def iter_records(path):
    load_workbook = check_support()
    try:
        with ExitStack() as stack:
            # Own the file handles even if load_workbook fails before returning.
            source_stream = stack.enter_context(path.open("rb"))
            cached_stream = stack.enter_context(path.open("rb"))
            workbook = stack.enter_context(closing(load_workbook(source_stream, read_only=True, data_only=False, keep_links=False)))
            cached = stack.enter_context(closing(load_workbook(cached_stream, read_only=True, data_only=True, keep_links=False)))
            for sheet_number, sheet in enumerate(workbook.worksheets, start=1):
                saved = cached[sheet.title]
                # Some exporters incorrectly declare A1:A1 despite containing more data.
                sheet.reset_dimensions()
                saved.reset_dimensions()
                columns = None
                with closing(sheet.iter_rows()) as rows, closing(saved.iter_rows()) as values:
                    for number, pair in enumerate(zip_longest(rows, values), start=1):
                        row, saved_row = pair
                        if row is None or saved_row is None or len(row) != len(saved_row):
                            raise _failure("As leituras da planilha e do cache não coincidem.",
                                           "xlsx_cache_mismatch", sheet=sheet_number, row=number)
                        if not any(cell.value is not None for cell in row):
                            continue
                        if columns is None:
                            headers = list(row)
                            while headers and headers[-1].value is None:
                                headers.pop()
                            if any(not isinstance(cell.value, str) or cell.data_type in {"f", "e"} for cell in headers):
                                raise _failure(f"Cabeçalho inválido na aba {sheet.title!r}, linha {number}; use nomes de colunas em texto.",
                                               "xlsx_header_not_text", sheet=sheet_number, row=number)
                            try:
                                columns = _header([cell.value for cell in headers])
                            except ConsolidationError as error:
                                error.details = reader_error_details(error, reason="xlsx_header_invalid",
                                                                     sheet=sheet_number, row=number)
                                raise
                            continue
                        if any(cell.value is not None for cell in row[len(columns):]):
                            raise _failure(f"Há dados além do cabeçalho na aba {sheet.title!r}, linha {number}.",
                                           "row_exceeds_header", sheet=sheet_number, row=number)
                        record = {}
                        for index, column in enumerate(columns):
                            cell = row[index] if index < len(row) else None
                            if cell is not None and cell.data_type == "f":
                                if not isinstance(cell.value, str):
                                    raise _failure("Fórmula matricial/especial não suportada; exporte para CSV.",
                                                   "special_formula_unsupported", sheet=sheet_number,
                                                   row=number, column=index + 1)
                                record[column] = {"$excel_formula": cell.value, "cached": _value(saved_row[index])}
                            else:
                                record[column] = _value(cell)
                        yield sheet.title, record
    except ConsolidationError:
        raise
    except Exception as error:
        # Library exceptions may embed source cell contents: report only the type.
        failure = ConsolidationError(f"Planilha XLSX inválida ou ilegível ({type(error).__name__}); confira o arquivo ou exporte para CSV.")
        failure.details = reader_error_details(error, reason="xlsx_unreadable")
        raise failure from None
