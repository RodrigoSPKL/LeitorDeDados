"""Read one XLS/XLSX in a child process; stdout is bounded JSON frames."""
from contextlib import closing
import json
import os
from pathlib import Path
import struct
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


MAX_REQUEST_BYTES = 64 * 1024
MAX_FRAME_BYTES = 32 * 1024**2


def _failure(message, reason):
    from leitor_dados.acervo_reader_errors import reader_error_details
    error = ValueError(message)
    error.details = reader_error_details(error, reason=reason)
    return error


def _disable_core_dump():
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ImportError, OSError, ValueError):
        pass


def _prepare_xml_backend(backend):
    """Opt-in diagnostic A/B; XML protections remain mandatory in both modes."""
    if backend == "default":
        return
    if backend != "python":
        raise _failure("Invalid XML diagnostic backend", "invalid_worker_request")
    loaded = sys.modules.get("xml.etree.ElementTree")
    if (sys.modules.get("_elementtree") is not None
            or loaded is not None and getattr(loaded, "Element", None) is not getattr(loaded, "_Element_Py", None)):
        raise _failure("XML accelerator already imported", "xml_backend_unavailable")
    # This runs in the fresh child, before importing any Excel/XML reader.
    # Expat remains native: this isolates one backend, not every native module.
    sys.modules["_elementtree"] = None
    os.environ["OPENPYXL_LXML"] = "False"
    import xml.etree.ElementTree as element_tree
    import defusedxml.ElementTree as protected_tree
    from openpyxl.xml import functions
    if (element_tree.Element is not getattr(element_tree, "_Element_Py", None)
            or protected_tree._TreeBuilder is not element_tree.TreeBuilder
            or functions.Element is not element_tree._Element_Py
            or functions.LXML or not functions.DEFUSEDXML):
        raise _failure("Protected Python XML backend unavailable", "xml_backend_unavailable")
    # defusedxml's fresh-module helper removes its temporary None sentinel.
    # Reinstall it so subsequent lazy imports cannot restore the accelerator.
    sys.modules["_elementtree"] = None


def _frame(record):
    if record.conteudo is not None:
        raise _failure("Excel worker does not transport binary attachments", "binary_transport_unsupported")
    value = {"tabela": record.tabela, "tipo": record.tipo, "dados": record.dados,
             "conteudo": None, "checkpoint": record.checkpoint}
    payload = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if not 0 < len(payload) <= MAX_FRAME_BYTES:
        raise _failure("Excel worker frame exceeds its limit", "worker_frame_limit")
    sys.stdout.buffer.write(struct.pack(">I", len(payload)))
    sys.stdout.buffer.write(payload)
    sys.stdout.buffer.flush()


def main():
    _disable_core_dump()
    try:
        raw = sys.stdin.buffer.readline(MAX_REQUEST_BYTES + 1)
        if not raw or len(raw) > MAX_REQUEST_BYTES:
            raise _failure("Invalid worker request size", "worker_request_limit")
        request = json.loads(raw)
        if (not isinstance(request, dict)
                or set(request) not in ({"path", "kind", "encoding", "checkpoint"},
                                        {"path", "kind", "encoding", "checkpoint", "xml_backend"})
                or request["kind"] not in ("xlsx", "xls") or not isinstance(request["path"], str)
                or not Path(request["path"]).is_absolute()
                or not isinstance(request["encoding"], str) or not request["encoding"]
                or request["checkpoint"] is not None and not isinstance(request["checkpoint"], dict)
                or request.get("xml_backend", "default") not in ("default", "python")):
            raise _failure("Invalid worker request", "invalid_worker_request")
        _prepare_xml_backend(request.get("xml_backend", "default") if request["kind"] == "xlsx" else "default")
        from leitor_dados.acervo_readers import read_source
        from leitor_dados.acervo_types import SourceRecord
        ordinal = (request["checkpoint"] or {}).get("ordinal", 0)
        if type(ordinal) is not int or ordinal < 0:
            raise _failure("Invalid worker ordinal", "worker_ordinal_invalid")
        with closing(read_source(Path(request["path"]), kind=request["kind"], encoding=request["encoding"],
                                 checkpoint=request["checkpoint"])) as records:
            for record in records:
                if request["kind"] == "xls":
                    # Old direct XLS checkpoints have sheet/row but no ordinal.
                    # Keep their parser positions exactly; ordinal is only the
                    # resumable transport counter, not the database row count.
                    if record.tipo != "controle":
                        ordinal += 1
                    record = SourceRecord(record.tabela, record.tipo, record.dados, record.conteudo,
                                          {**record.checkpoint, "ordinal": ordinal})
                _frame(record)
        return 0
    except Exception as error:
        # Do not print exception args or source cell contents. Native crashes are
        # described by -X faulthandler on stderr, which never carries the protocol.
        from leitor_dados.acervo_reader_errors import worker_error_details
        print(json.dumps({"worker_error": worker_error_details(error)}, ensure_ascii=True),
              file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
