"""Explicit field mappings and integrity rules for the combined physical table."""
import hashlib

from .contacts_import import HEADERS, _json, _quoted
from .uf_subset import FIELDS


class UnifiedError(ValueError):
    pass


SOURCE_KEYS = {"auxilio": "cpf", "telefones": "documento", "enderecos": "documento"}
SOURCE_FIELDS = {
    "auxilio": (*FIELDS, "fonte_id", "tabela_origem", "dados_original", "arquivo_origem"),
    "telefones": HEADERS["telefones"],
    "enderecos": HEADERS["enderecos"],
}
TARGET_MAPS = {
    "auxilio": {name: "nome" if name == "nome" else "auxilio_" + name
                for name in SOURCE_FIELDS["auxilio"] if name != "cpf"},
    "telefones": {name: name if name in {"ddd", "telefone", "whatsapp"} else "telefone_" + name
                  for name in SOURCE_FIELDS["telefones"] if name != "documento"},
    "enderecos": {name: name if name in {"cep", "uf", "cidade", "bairro", "endereco", "latitude", "longitude"}
                  else "endereco_" + name
                  for name in SOURCE_FIELDS["enderecos"] if name != "documento"},
}
LINEAGE = {"auxilio": "auxilio_id", "telefones": "telefone_id", "enderecos": "endereco_id"}
OUTPUT_COLUMNS = ("documento", *LINEAGE.values(),
                  *(target for mapping in TARGET_MAPS.values() for target in mapping.values()))
OUTPUT_TYPES = {name: "INTEGER" if name in {*LINEAGE.values(), "auxilio_fonte_id"} else "TEXT"
                for name in OUTPUT_COLUMNS}
MAX_UNIFIED_RECORD_BYTES = 32 * 1024**2


def join_key(value):
    """Preserve nonempty keys exactly; missing identifiers never link records."""
    if not isinstance(value, str):
        raise UnifiedError("Documento da origem deve ser texto.")
    return value if value.strip() else None


def projection(anchor, aliases):
    """Return fixed SQL expressions in OUTPUT_COLUMNS order for one outer branch."""
    current = aliases.get(anchor)
    if current is None:
        raise UnifiedError("Origem principal da projecao ausente.")
    result = [f"{_quoted(current)}.{_quoted(SOURCE_KEYS[anchor])}"]
    result.extend(f"{_quoted(aliases[role])}.source_id" if aliases.get(role) is not None else "NULL"
                  for role in LINEAGE)
    for role, mapping in TARGET_MAPS.items():
        alias = aliases.get(role)
        result.extend(f"{_quoted(alias)}.{_quoted(field)}" if alias is not None else "NULL"
                      for field in mapping)
    return result


def validate_source_row(role, source_id, digest, values):
    """Check the original source hash and all data before joining it to others."""
    if type(source_id) is not int or source_id < 1 or len(values) != len(SOURCE_FIELDS[role]):
        raise UnifiedError("Identidade ou campos da origem inconsistentes.")
    data = dict(zip(SOURCE_FIELDS[role], values))
    if role == "auxilio":
        if (any(not isinstance(data[name], str) for name in FIELDS)
                or type(data["fonte_id"]) is not int
                or not isinstance(data["dados_original"], str)
                or not isinstance(data["arquivo_origem"], str)
                or data["tabela_origem"] is not None and not isinstance(data["tabela_origem"], str)):
            raise UnifiedError("Tipos dos campos de auxilio inconsistentes.")
        from .uf_subset import _fields
        payload = data["dados_original"].encode("utf-8")
        if _fields(data["dados_original"], data["uf"], source_id) != tuple(data[name] for name in FIELDS):
            raise UnifiedError("Campos de auxilio divergem do registro original.")
    else:
        if any(not isinstance(value, str) for value in values):
            raise UnifiedError("Campos de contato devem permanecer como texto.")
        payload = _json(data).encode("utf-8")
    if not isinstance(digest, bytes) or len(digest) != 32 or hashlib.sha256(payload).digest() != digest:
        raise UnifiedError("Hash da origem divergente; unificacao interrompida.")


def validate_output_row(values):
    if len(values) != len(OUTPUT_COLUMNS):
        raise UnifiedError("Quantidade de campos da linha unificada incorreta.")
    data = dict(zip(OUTPUT_COLUMNS, values))
    if not isinstance(data["documento"], str):
        raise UnifiedError("Documento da linha unificada deve ser texto.")
    for name, value in data.items():
        if value is not None and (type(value) is not int if OUTPUT_TYPES[name] == "INTEGER"
                                  else not isinstance(value, str)):
            raise UnifiedError("Tipo de campo da linha unificada inconsistente.")
    present = 0
    for role, identifier in LINEAGE.items():
        record_id = data[identifier]
        if record_id is None:
            if any(data[name] is not None for name in TARGET_MAPS[role].values()):
                raise UnifiedError("Campos preenchidos sem registro de origem correspondente.")
        else:
            if record_id < 1:
                raise UnifiedError("Identificador de origem da linha unificada invalido.")
            present += 1
            required = FIELDS if role == "auxilio" else HEADERS[role]
            if any(data[target] is None for name, target in TARGET_MAPS[role].items() if name in required):
                raise UnifiedError("Campo obrigatorio da origem ausente na linha unificada.")
            if role == "auxilio" and any(data[TARGET_MAPS[role][name]] is None
                                         for name in ("fonte_id", "dados_original", "arquivo_origem")):
                raise UnifiedError("Metadados obrigatorios do auxilio ausentes na linha unificada.")
    if present == 0 or join_key(data["documento"]) is None and present != 1:
        raise UnifiedError("Relacionamento de documentos vazios ou origens da linha inconsistente.")


def row_hash(values):
    validate_output_row(values)
    payload = _json(list(values)).encode("utf-8")
    if len(payload) > MAX_UNIFIED_RECORD_BYTES:
        raise UnifiedError("Linha unificada excede o limite de 32 MiB.")
    return hashlib.sha256(payload).digest()
