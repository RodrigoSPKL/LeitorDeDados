"""Fixed operation registry and validation for the common API entry point."""
from dataclasses import dataclass
import json
from types import MappingProxyType

from pydantic import BaseModel, ConfigDict, Field, StrictStr

from .portal_api import (AcervoGlobalSearchBody, AcervoRecordsBody, AcervoSourcesBody,
                         ExportBody, LoginBody, PersonBody, ResultsExportBody, SearchBody)


class EmptyBody(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class ApiCall(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    acao: StrictStr = Field(min_length=1, max_length=64)
    dados: dict = Field(default_factory=dict)


@dataclass(frozen=True)
class Operation:
    method: str
    path: str
    model: type[BaseModel]


# Caller input can never choose a URL, HTTP method, SQL, file or header.
OPERATIONS = MappingProxyType({
    'saude': Operation('GET', '/health/live', EmptyBody),
    'auth.entrar': Operation('POST', '/api/portal/session', LoginBody),
    'auth.sair': Operation('DELETE', '/api/portal/session', EmptyBody),
    'status': Operation('GET', '/api/portal/status', EmptyBody),
    'pessoas.buscar': Operation('POST', '/api/portal/search', SearchBody),
    'pessoas.detalhes': Operation('POST', '/api/portal/person', PersonBody),
    'pessoas.exportar': Operation('POST', '/api/portal/export', ExportBody),
    'resultados.exportar': Operation('POST', '/api/portal/results/export', ResultsExportBody),
    'fontes.status': Operation('GET', '/api/portal/acervo/status', EmptyBody),
    'fontes.listar': Operation('POST', '/api/portal/acervo/sources', AcervoSourcesBody),
    'fontes.registros': Operation('POST', '/api/portal/acervo/records', AcervoRecordsBody),
    'fontes.buscar': Operation('POST', '/api/portal/acervo/search', AcervoGlobalSearchBody),
})


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON field')
        result[key] = value
    return result


def _constant(_value):
    raise ValueError('Nonstandard JSON constant')


def decode_call(body, *, integration=False):
    call = ApiCall.model_validate(json.loads(body, object_pairs_hook=_unique, parse_constant=_constant))
    operation = OPERATIONS.get(call.acao)
    if operation is None:
        raise ValueError('Unknown operation')
    model = EmptyBody if integration and call.acao == 'auth.entrar' else operation.model
    validated = model.model_validate(call.dados)
    payload = json.dumps(validated.model_dump(), ensure_ascii=True).encode() if operation.method == 'POST' else b''
    return operation, payload
