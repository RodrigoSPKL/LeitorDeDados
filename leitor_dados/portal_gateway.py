"""One public listener, a browser BFF and separately keyed integration routes.

The search API is an internal ASGI application, never another TCP listener.
Requests are forwarded in process with fresh scopes and no shared cookie jar.
"""
from contextlib import asynccontextmanager
from http.cookies import SimpleCookie
import hashlib
import hmac
import json
import re
import secrets
from tempfile import TemporaryFile

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from .portal_api import COOKIE, PORTAL_HEADERS, PortalBodyLimit, create_portal_app
from .portal_api_helper import decode_call


WEB_PREFIX = '/web/portal'
API_PREFIX = '/api/portal'
WEB_COOKIE = 'leitor_web_session'
_TOKEN = re.compile(r'[A-Za-z0-9_-]{43}\Z')


def create_portal_gateway(*, api_key, integration_key, **options):
    for value in (api_key, integration_key):
        if not isinstance(value, str) or not 24 <= len(value) <= 512:
            raise ValueError('Configure chaves distintas e validas para site e integracao.')
    if secrets.compare_digest(api_key.encode(), integration_key.encode()):
        raise ValueError('Site e API precisam de chaves distintas.')
    internal = create_portal_app(api_key=api_key, **options)
    web_secret = secrets.token_bytes(32)

    def sign(token):
        return token + '.' + hmac.new(web_secret, token.encode(), hashlib.sha256).hexdigest()

    def web_token(value):
        if not isinstance(value, str) or len(value) > 128:
            return None
        token, sep, _signature = value.partition('.')
        if not sep or not _TOKEN.fullmatch(token):
            return None
        return token if secrets.compare_digest(value.encode(), sign(token).encode()) else None

    @asynccontextmanager
    async def lifespan(app):
        async with internal.router.lifespan_context(internal):
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(PortalBodyLimit)

    @app.middleware('http')
    async def access(request: Request, call_next):
        if request.method in {'POST', 'DELETE'}:
            origin = request.headers.get('origin')
            if (request.headers.get('sec-fetch-site') == 'cross-site'
                    or origin and origin != str(request.base_url).rstrip('/')):
                return JSONResponse({'detail': 'Origem da solicitação não permitida.'},
                                    status_code=403, headers=PORTAL_HEADERS)
        if request.url.path == API_PREFIX or request.url.path.startswith(API_PREFIX + '/'):
            keys = request.headers.getlist('x-api-key')
            if (len(keys) != 1 or len(keys[0]) > 512
                    or not secrets.compare_digest(keys[0].encode(), integration_key.encode())):
                return JSONResponse({'detail': 'Chave de integração ausente ou inválida. Use X-API-Key.'},
                                    status_code=401, headers=PORTAL_HEADERS)
        response = await call_next(request)
        response.headers.update(PORTAL_HEADERS)
        return response

    async def relay(request, path, *, web=False, integration=False, method=None, body=None):
        method = method or request.method
        body = await request.body() if body is None else body
        # An integration client proves its independent credential at the gateway.
        # The master web-login secret is supplied only by this backend.
        if integration and path == API_PREFIX + '/session' and method == 'POST':
            body = json.dumps({'api_key': api_key}).encode()
        headers = [(key, value) for key, value in request.scope['headers']
                   if key in {b'host', b'content-type', b'origin', b'sec-fetch-site'}]
        token = web_token(request.cookies.get(WEB_COOKIE)) if web else request.cookies.get(COOKIE) if integration else None
        if token and _TOKEN.fullmatch(token):
            headers.append((b'cookie', f'{COOKIE}={token}'.encode()))
        headers = [(key, value) for key, value in headers if key != b'content-length']
        if integration and path == API_PREFIX + '/session' and method == 'POST':
            headers = [(key, value) for key, value in headers if key != b'content-type']
            headers.append((b'content-type', b'application/json'))
        headers.append((b'content-length', str(len(body)).encode()))
        # Do not reuse routing/exception/exit-stack state from the public app.
        scope = {key: request.scope[key] for key in
                 ('type', 'asgi', 'http_version', 'server', 'client', 'scheme', 'method')
                 if key in request.scope}
        scope.update(path=path, raw_path=path.encode(), root_path='', method=method,
                     query_string=b'', headers=headers)
        consumed, start, chunks = False, None, []
        spool = TemporaryFile('w+b') if path == API_PREFIX + '/results/export' else None

        async def receive():
            nonlocal consumed
            if not consumed:
                consumed = True
                return {'type': 'http.request', 'body': body, 'more_body': False}
            return await request.receive()

        async def send(message):
            nonlocal start
            if message['type'] == 'http.response.start':
                start = message
            elif message['type'] == 'http.response.body':
                if spool is not None:
                    spool.write(message.get('body', b''))
                else:
                    chunks.append(message.get('body', b''))

        try:
            await internal(scope, receive, send)
        except Exception:
            if spool is not None:
                spool.close()
            return JSONResponse({'detail': 'Serviço de consulta indisponível.'},
                                status_code=503, headers=PORTAL_HEADERS)
        if start is None:
            if spool is not None:
                spool.close()
            return JSONResponse({'detail': 'Resposta de consulta indisponível.'},
                                status_code=503, headers=PORTAL_HEADERS)
        if spool is not None:
            from .portal_result_exports import file_chunks
            size = spool.tell()
            spool.seek(0)
            response = StreamingResponse(file_chunks(spool), status_code=start['status'],
                                         background=BackgroundTask(spool.close),
                                         headers={'Content-Length': str(size)})
        else:
            response = Response(content=b''.join(chunks), status_code=start['status'])
        skip = {b'connection', b'transfer-encoding', b'content-length', b'date', b'server'}
        for key, value in start.get('headers', []):
            if key.lower() in skip:
                continue
            if web and key.lower() == b'set-cookie':
                jar = SimpleCookie()
                jar.load(value.decode('latin1'))
                if COOKIE not in jar:
                    continue
                original = jar[COOKIE]
                token = original.value
                if token and not _TOKEN.fullmatch(token):
                    if spool is not None:
                        spool.close()
                    return JSONResponse({'detail': 'Sessão de consulta indisponível.'},
                                        status_code=503, headers=PORTAL_HEADERS)
                result = SimpleCookie()
                result[WEB_COOKIE] = sign(token) if token else ''
                for attr, attr_value in original.items():
                    if attr_value:
                        result[WEB_COOKIE][attr] = attr_value
                result[WEB_COOKIE]['path'] = WEB_PREFIX
                value = result[WEB_COOKIE].OutputString().encode('latin1')
            response.raw_headers.append((key, value))
        return response

    async def dispatch(request, *, integration):
        if request.headers.get('content-type', '').split(';')[0].strip().lower() != 'application/json':
            return JSONResponse({'detail': 'Envie o corpo como JSON.'}, status_code=415, headers=PORTAL_HEADERS)
        try:
            operation, payload = decode_call(await request.body(), integration=integration)
        except (ValueError, UnicodeError, RecursionError):
            return JSONResponse({'detail': 'Solicitação inválida. Confira acao e dados da operação.'},
                                status_code=422, headers=PORTAL_HEADERS)
        return await relay(request, operation.path, method=operation.method, body=payload,
                           web=not integration, integration=integration)

    @app.post(WEB_PREFIX)
    async def web(request: Request):
        return await dispatch(request, integration=False)

    @app.post(API_PREFIX)
    async def integration(request: Request):
        return await dispatch(request, integration=True)

    @app.get('/')
    @app.get('/portal.js')
    @app.get('/api-helper.js')
    @app.get('/acervo.js')
    @app.get('/portal.css')
    @app.get('/health/live')
    async def public_asset(request: Request):
        return await relay(request, request.url.path)

    return app
