"""Authenticated, local-first portal for the portable unified database."""
from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from collections import defaultdict, deque
import hashlib
import os
from pathlib import Path
import secrets
import sqlite3
from threading import BoundedSemaphore, Lock
import time
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator

from .api import SearchBodyLimit, _secret
from .portal_search import PortalSearch


COOKIE = "leitor_portal_session"
SESSION_SECONDS = 8 * 60 * 60
STATIC = Path(__file__).with_name("static")
PORTAL_HEADERS = {
    "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
}


class Filters(BaseModel):
    model_config = ConfigDict(extra="forbid")
    q: Annotated[StrictStr, Field(max_length=256)] = ""
    documento: Annotated[StrictStr, Field(max_length=256)] = ""
    nome: Annotated[StrictStr, Field(max_length=256)] = ""
    telefone: Annotated[StrictStr, Field(max_length=256)] = ""
    cep: Annotated[StrictStr, Field(max_length=256)] = ""
    uf: Annotated[StrictStr, Field(max_length=2)] = ""
    cidade: Annotated[StrictStr, Field(max_length=256)] = ""
    bairro: Annotated[StrictStr, Field(max_length=256)] = ""
    endereco: Annotated[StrictStr, Field(max_length=256)] = ""


class SearchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filters: Filters = Field(default_factory=Filters)
    limit: Annotated[int, Field(strict=True, ge=1, le=100)] = 25
    cursor: Annotated[StrictStr, Field(max_length=4096)] | None = None


class PersonBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    documento: Annotated[StrictStr, Field(min_length=1, max_length=256)]


class ExportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    format: Literal["xlsx", "pdf"]
    filters: Filters = Field(default_factory=Filters)
    limit: Annotated[int, Field(strict=True, ge=1, le=10000)] = 1000


class ResultsExportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    format: Literal["xlsx", "pdf"]
    filters: Filters = Field(default_factory=Filters)
    archive_query: Annotated[StrictStr, Field(max_length=256)] = ""
    scope: Literal["search"] = "search"
    limit: Annotated[int, Field(strict=True, ge=1, le=2**53 - 1)] | None = None


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    api_key: Annotated[StrictStr, Field(min_length=1, max_length=512)]


class AcervoSourcesBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    q: Annotated[StrictStr, Field(max_length=128)] = ""
    after_id: Annotated[int, Field(strict=True, ge=0, le=2**53 - 1)] = 0
    limit: Annotated[int, Field(strict=True, ge=1, le=100)] = 50


class AcervoRecordsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: Annotated[int, Field(strict=True, ge=1, le=2**53 - 1)]
    q: Annotated[StrictStr, Field(max_length=256)] = ""
    after_id: Annotated[int, Field(strict=True, ge=0, le=2**53 - 1)] = 0
    limit: Annotated[int, Field(strict=True, ge=1, le=50)] = 25


class AcervoGlobalSearchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    q: Annotated[StrictStr, Field(min_length=1, max_length=256)]
    after_id: Annotated[int, Field(strict=True, ge=0, le=2**53 - 1)] = 0
    limit: Annotated[int, Field(strict=True, ge=1, le=50)] = 25

    @field_validator("q")
    @classmethod
    def require_search_text(cls, value):
        if not value.strip() or "\x00" in value:
            raise ValueError("Search text is required")
        return value


class PortalBodyLimit(SearchBodyLimit):
    async def __call__(self, scope, receive, send):
        # Reuse the bounded receive implementation without changing its legacy API.
        path = scope.get("path", "")
        if scope["type"] == "http" and scope.get("method") == "POST" and (path in {"/api/portal", "/web/portal"} or path.startswith(("/api/portal/", "/web/portal/"))):
            replaced = dict(scope, path="/v1/search")

            async def application(_scope, replay, output):
                await self.app(scope, replay, output)

            await SearchBodyLimit(application)(replaced, receive, send)
        else:
            await self.app(scope, receive, send)


def _failure(error):
    # Only controlled class names are used; raw SQLite/record errors stay private.
    name = type(error).__name__
    if name in {"PortalTimeout", "PortalQueryTimeout"}:
        return HTTPException(503, "A busca excedeu o tempo disponível. Acrescente CPF, cidade ou outro filtro.")
    if name in {"PortalUnavailable", "PortalIndexUnavailable"}:
        return HTTPException(503, "O índice de pesquisa ainda não está disponível. Confira a preparação no servidor.")
    if name in {"PortalCursorError", "PortalCursorExpired"}:
        return HTTPException(409, "A pesquisa mudou ou a página expirou. Faça uma nova busca.")
    if isinstance(error, (ValueError, LookupError)):
        return HTTPException(400, "Confira os filtros: use ao menos duas letras em textos ou três dígitos em números.")
    return HTTPException(503, "Não foi possível concluir a consulta. Confira o índice e tente novamente.")


def _acervo_failure(error):
    name = type(error).__name__
    if name == "AcervoIndexUnavailable":
        return HTTPException(503, "O índice de busca do acervo não está disponível. Execute scripts/indexar_acervo.py no Linux; a varredura lenta não será iniciada.")
    if name == "AcervoIndexQueryError":
        return HTTPException(400, "Use pelo menos três caracteres e até 256 na busca indexada. O termo é pesquisado literalmente.")
    if name == "AcervoSourceNotFound":
        return HTTPException(404, "Fonte não encontrada neste acervo.")
    if name == "AcervoBrowserTimeout":
        return HTTPException(503, "A leitura demorou além do limite. Tente outra fonte ou um ID posterior.")
    if name == "AcervoBrowserUnavailable" or isinstance(error, (OSError, sqlite3.Error)):
        return HTTPException(503, "Não foi possível ler este trecho do acervo. Tente outra fonte ou um ID posterior.")
    if isinstance(error, ValueError):
        return HTTPException(400, "Confira o termo de busca, a fonte, o ID inicial e o limite da página.")
    return HTTPException(503, "Não foi possível consultar o acervo neste momento.")


def create_portal_app(database=None, index=None, api_key=None, *, store=None, secure_cookie=None,
                      acervo_database=None, acervo_store=None, search_enabled=True,
                      acervo_index=None, acervo_scan=False):
    """Serve the actual local database; never falls back to fictitious records."""
    database = Path(database or os.environ.get("PORTAL_DATABASE", "DF_Unificada.sqlite"))
    index = Path(index or os.environ.get("PORTAL_INDEX", str(database.with_name("DF_Pesquisa.sqlite"))))
    acervo_database = acervo_database or os.environ.get("PORTAL_ACERVO_DATABASE")
    if acervo_scan and acervo_index:
        raise ValueError("Escolha o índice do acervo ou a varredura explícita.")
    acervo_index = None if acervo_scan else (acervo_index or os.environ.get("PORTAL_ACERVO_INDEX"))
    sessions, failures = {}, defaultdict(deque)
    state_lock, query_slots, export_slots = Lock(), BoundedSemaphore(4), BoundedSemaphore(1)

    @asynccontextmanager
    async def lifespan(app):
        app.state.api_key = _secret(api_key, "PORTAL_KEY", 24)
        app.state.search = (store if store is not None else PortalSearch(index, database)) if search_enabled else None
        if acervo_store is not None:
            app.state.acervo = acervo_store
        elif acervo_database:
            from .acervo_browser import AcervoBrowser
            source_path = Path(acervo_database)
            search_path = None if acervo_scan else (Path(acervo_index) if acervo_index else
                                                   source_path.with_name(source_path.stem + "_Pesquisa.sqlite"))
            app.state.acervo = AcervoBrowser(source_path, search_index=search_path)
        else:
            app.state.acervo = None
        try:
            yield
        finally:
            with state_lock:
                sessions.clear()
                failures.clear()
            app.state.api_key = ""
            app.state.search = None
            app.state.acervo = None

    app = FastAPI(title="Leitor · Pesquisa", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(PortalBodyLimit)

    @app.middleware("http")
    async def privacy(request: Request, call_next):
        if request.method in {"POST", "DELETE"}:
            origin = request.headers.get("origin")
            if request.headers.get("sec-fetch-site") == "cross-site" or origin and origin != str(request.base_url).rstrip("/"):
                return JSONResponse(status_code=403, content={"detail": "Origem da solicitação não permitida."})
        response = await call_next(request)
        response.headers.update(PORTAL_HEADERS)
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, error):
        return JSONResponse(status_code=422, content={"detail": "Solicitação inválida. Confira os campos e limites."})

    def valid_session(request):
        token = request.cookies.get(COOKIE, "")
        if not token:
            return False
        now = time.monotonic()
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        with state_lock:
            expiry = sessions.get(digest, 0)
            if expiry <= now:
                sessions.pop(digest, None)
                return False
        return True

    def authenticated(request: Request):
        if not valid_session(request):
            raise HTTPException(401, "Entre com sua chave de acesso para pesquisar.")
        if request.app.state.search is None:
            raise HTTPException(503, "A pesquisa de pessoas não está configurada neste servidor. Use Analisar fontes.")
        return request.app.state.search

    def authenticated_acervo(request: Request):
        if not valid_session(request):
            raise HTTPException(401, "Entre com sua chave de acesso para analisar as fontes.")
        if request.app.state.acervo is None:
            raise HTTPException(503, "O acervo por fonte ainda não está configurado neste servidor.")
        return request.app.state.acervo

    @contextmanager
    def query_slot(export=False):
        semaphore = export_slots if export else query_slots
        if not semaphore.acquire(blocking=False):
            raise HTTPException(503, "Há outras consultas em andamento. Aguarde e tente novamente.")
        try:
            yield
        finally:
            semaphore.release()

    @app.get("/", response_class=HTMLResponse)
    def home():
        return HTMLResponse((STATIC / "portal.html").read_text(encoding="utf-8"))

    @app.get("/portal.css")
    def stylesheet():
        return Response((STATIC / "portal.css").read_text(encoding="utf-8"), media_type="text/css")

    @app.get("/portal.js")
    def javascript():
        return Response((STATIC / "portal.js").read_text(encoding="utf-8"), media_type="text/javascript")

    @app.get("/api-helper.js")
    def api_helper():
        return Response((STATIC / "api-helper.js").read_text(encoding="utf-8"), media_type="text/javascript")

    @app.get("/acervo.js")
    def acervo_javascript():
        return Response((STATIC / "acervo.js").read_text(encoding="utf-8"), media_type="text/javascript")

    @app.get("/health/live")
    def live():
        return {"status": "alive"}

    @app.get("/api/portal/status")
    def status(request: Request):
        authorized = valid_session(request)
        try:
            result = dict(request.app.state.search.status()) if request.app.state.search is not None else {"state": "disabled"}
        except (ValueError, OSError, sqlite3.Error):
            result = {"state": "invalid"}
        if not authorized:
            result = {"state": result.get("state", "missing")}
        result["acervo"] = {"configured": request.app.state.acervo is not None}
        result["auth_required"] = not authorized
        if authorized:
            from .portal_result_exports import capability
            result["exportacao_unificada"] = capability(
                request.app.state.search is not None or request.app.state.acervo is not None)
        return result

    @app.post("/api/portal/session")
    def login(body: LoginBody, request: Request):
        ip = request.client.host if request.client else "local"
        now = time.monotonic()
        with state_lock:
            # Bound both failed attempts and the bookkeeping for unknown clients.
            for address in list(failures):
                while failures[address] and failures[address][0] < now - 60:
                    failures[address].popleft()
                if not failures[address]:
                    del failures[address]
            if len(failures.get(ip, ())) >= 10:
                raise HTTPException(429, "Muitas tentativas. Aguarde um minuto.")
            if not secrets.compare_digest(body.api_key.encode("utf-8", errors="surrogatepass"), request.app.state.api_key.encode("utf-8")):
                if len(failures) >= 4096:
                    failures.pop(next(iter(failures)))
                failures[ip].append(now)
                raise HTTPException(401, "Chave de acesso inválida.")
            failures.pop(ip, None)
            for token_digest, expiry in list(sessions.items()):
                if expiry <= now:
                    del sessions[token_digest]
            if len(sessions) >= 2048:
                raise HTTPException(503, "Limite de sessões atingido. Tente novamente mais tarde.")
            token = secrets.token_urlsafe(32)
            sessions[hashlib.sha256(token.encode()).digest()] = now + SESSION_SECONDS
        response = JSONResponse({"authenticated": True, "expires_in": SESSION_SECONDS})
        response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, httponly=True,
                            secure=secure_cookie if secure_cookie is not None else request.url.scheme == "https",
                            samesite="strict", path="/api/portal")
        return response

    @app.delete("/api/portal/session")
    def logout(request: Request):
        digest = hashlib.sha256(request.cookies.get(COOKIE, "").encode("utf-8")).digest()
        with state_lock:
            sessions.pop(digest, None)
        response = JSONResponse({"authenticated": False})
        response.delete_cookie(COOKIE, path="/api/portal")
        return response

    @app.post("/api/portal/search")
    def search(body: SearchBody, database=Depends(authenticated)):
        with query_slot():
            try:
                return database.search(body.filters.model_dump(), limit=body.limit, cursor=body.cursor)
            except Exception as error:
                raise _failure(error) from None

    @app.get("/api/portal/acervo/status")
    def acervo_status(acervo=Depends(authenticated_acervo)):
        with query_slot():
            try:
                return acervo.status()
            except Exception as error:
                raise _acervo_failure(error) from None

    @app.post("/api/portal/acervo/sources")
    def acervo_sources(body: AcervoSourcesBody, acervo=Depends(authenticated_acervo)):
        with query_slot():
            try:
                return acervo.sources(q=body.q, after_id=body.after_id, limit=body.limit)
            except Exception as error:
                raise _acervo_failure(error) from None

    @app.post("/api/portal/acervo/records")
    def acervo_records(body: AcervoRecordsBody, acervo=Depends(authenticated_acervo)):
        with query_slot():
            try:
                options = {"after_id": body.after_id, "limit": body.limit}
                if body.q:
                    options["q"] = body.q
                return acervo.records(body.source_id, **options)
            except Exception as error:
                raise _acervo_failure(error) from None

    @app.post("/api/portal/acervo/search")
    def acervo_global_search(body: AcervoGlobalSearchBody, acervo=Depends(authenticated_acervo)):
        with query_slot():
            try:
                return acervo.global_search(q=body.q, after_id=body.after_id, limit=body.limit)
            except Exception as error:
                raise _acervo_failure(error) from None

    @app.post("/api/portal/person")
    def person(body: PersonBody, database=Depends(authenticated)):
        with query_slot():
            try:
                result = database.person(body.documento)
            except Exception as error:
                raise _failure(error) from None
            if result is None:
                raise HTTPException(404, "Documento não encontrado.")
            return result

    @app.post("/api/portal/results/export")
    def export_results(body: ResultsExportBody, request: Request):
        if not valid_session(request):
            raise HTTPException(401, "Entre com sua chave de acesso para exportar.")
        from .portal_result_exports import build_export, file_chunks
        with query_slot(export=True):
            try:
                output, summary = build_export(
                    request.app.state.search, request.app.state.acervo,
                    body.filters.model_dump(), format=body.format,
                    archive_text=body.archive_query, limit=body.limit)
            except Exception as error:
                raise _failure(error) from None
        content_type = "application/pdf" if body.format == "pdf" else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        return StreamingResponse(file_chunks(output), media_type=content_type,
                                 background=BackgroundTask(output.close), headers={
            "Content-Disposition": f'attachment; filename="Resultados-unificados.{body.format}"',
            "X-Exported-Records": str(summary["registros"]),
            "X-Exported-People": str(summary["pessoas"]),
            "X-Exported-Archive": str(summary["acervo"]),
            "X-Export-Coverage": "partial" if summary["coverage_partial"] else "available",
        })

    @app.post("/api/portal/export")
    def export(body: ExportBody, database=Depends(authenticated)):
        from .portal_exports import export_pdf, export_xlsx
        if body.format == "pdf" and body.limit > 500:
            raise HTTPException(400, "Para PDF, selecione até 500 pessoas por exportação.")
        with query_slot(export=True):
            try:
                people = database.export_people(body.filters.model_dump(), limit=body.limit)
                payload = (export_xlsx if body.format == "xlsx" else export_pdf)(
                    people, filters={**body.filters.model_dump(), "limit": body.limit})
            except Exception as error:
                if type(error).__name__ in {"ExportLimitError", "PortalExportError"}:
                    raise HTTPException(413, "A exportação ficou muito grande. Reduza o limite de pessoas ou refine os filtros.") from None
                raise _failure(error) from None
        content_type = "application/pdf" if body.format == "pdf" else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        return Response(payload, media_type=content_type, headers={
            "Content-Disposition": f'attachment; filename="consulta-leitor.{body.format}"',
            "X-Export-People": str(len(people)), "X-Export-Limit": str(body.limit),
        })

    return app
