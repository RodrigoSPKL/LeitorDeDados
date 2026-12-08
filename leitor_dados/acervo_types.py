"""Shared, loss-aware values for the append-only local archive importer."""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import base64
import math


class AcervoReadError(ValueError):
    pass


@dataclass(frozen=True)
class SourceRecord:
    tabela: str
    tipo: str
    dados: object
    conteudo: bytes | None
    checkpoint: dict


def cell_value(value):
    if isinstance(value, bytes):
        return {"$bytes_base64": base64.b64encode(value).decode("ascii")}
    if isinstance(value, (datetime, date, time)):
        return {"$" + type(value).__name__: value.isoformat()}
    if isinstance(value, timedelta):
        return {"$duration_seconds": value.total_seconds()}
    if isinstance(value, Decimal):
        return {"$decimal": str(value)}
    if isinstance(value, float) and not math.isfinite(value):
        return {"$float": repr(value)}
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, (tuple, list)):
        return [cell_value(item) for item in value]
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return {key: cell_value(item) for key, item in value.items()}
    raise AcervoReadError("Tipo de valor nao suportado; fonte preservada.")


def record_data(columns, values):
    """Duplicate/blank headers and ragged rows keep every positional value."""
    columns, values = list(columns), [cell_value(value) for value in values]
    if (len(columns) == len(values) and all(isinstance(key, str) and key for key in columns)
            and len(set(columns)) == len(columns)):
        return dict(zip(columns, values))
    return {"$colunas": columns, "$valores": values}
