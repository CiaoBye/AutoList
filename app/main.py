"""AutoList FastAPI entrypoint: middleware, routers, and application lifespan."""
from __future__ import annotations
import asyncio
import os
import time
import zlib
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from . import state
from .api import backups, completion, downloads, films, history, home, images, logs, picks, playlists, search, selection, sites, sync, system, timeline
from .clients import close_search_clients
from .config import APP_VERSION, access_token, access_token_is_strong, access_token_required, access_token_strength_enforced, load_runtime_settings
from .database import cleanup_old_data, connect, initialize
from .logs import configure_logging, event_logger
from .schemas import MAX_IMPORT_JSON_BYTES
from .security import extract_access_token, is_signed_media_path, media_signature_matches, sanitize_sensitive_text, token_matches
from .services.automation import sync_scheduler
from .state import AUTH_EXEMPT_PATHS
from .tasks import recover_after_restart
_ENABLE_DOCS = os.getenv("AUTOLIST_ENABLE_DOCS", "").strip().lower() == "true"
_COMPRESSIBLE_TYPES = ("text/", "application/json", "application/javascript", "application/manifest+json", "application/xml", "image/svg+xml")
_COMPRESS_MIN_BYTES = 1024
MAX_REQUEST_BODY_BYTES = 5 * 1024 * 1024
IMPORT_XLSX_BASE64_MAX_CHARS = 50_000_000
IMPORT_CSV_MAX_CHARS = 20_000_000
IMPORT_JSON_ESCAPE_MAX_BYTES_PER_CHAR = 12
IMPORT_JSON_ENVELOPE_BYTES = 4096
MAX_IMPORT_HTTP_BODY_BYTES = max(
    IMPORT_XLSX_BASE64_MAX_CHARS + IMPORT_JSON_ENVELOPE_BYTES,
    IMPORT_CSV_MAX_CHARS * IMPORT_JSON_ESCAPE_MAX_BYTES_PER_CHAR + IMPORT_JSON_ENVELOPE_BYTES,
    MAX_IMPORT_JSON_BYTES * 3 + IMPORT_JSON_ENVELOPE_BYTES,
)
IMPORT_ROUTE_PATHS = frozenset({"/api/playlists/import", "/api/playlists/import/preview"})
TOKEN_FAILURE_WINDOW_SECONDS = 60
TOKEN_FAILURE_LIMIT = 10
_MAX_TRACKED_FAILURE_IPS = 1000
_token_failure_by_ip: dict[str, list[float]] = {}
@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    initialize()
    load_runtime_settings()
    configure_logging()
    cleanup_old_data()
    with connect() as conn:
        recover_after_restart(conn)
    state.scheduler_task = asyncio.create_task(sync_scheduler())
    try:
        yield
    finally:
        if state.scheduler_task:
            state.scheduler_task.cancel()
            await asyncio.gather(state.scheduler_task, return_exceptions=True)
        await close_search_clients()
app = FastAPI(
    title="AutoList", version=APP_VERSION, lifespan=lifespan,
    docs_url="/docs" if _ENABLE_DOCS else None, redoc_url="/redoc" if _ENABLE_DOCS else None, openapi_url="/openapi.json" if _ENABLE_DOCS else None,
)
def _compressible(headers: MutableHeaders) -> bool:
    ct = headers.get("content-type", "").lower()
    return "content-encoding" not in headers and ct.startswith(_COMPRESSIBLE_TYPES) and not ct.startswith("text/event-stream")
class TextCompressionMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or "gzip" not in Headers(scope=scope).get("accept-encoding", "").lower():
            await self.app(scope, receive, send)
            return
        pending: Message | None = None
        compressor: Any = None
        async def wrapped(message: Message) -> None:
            nonlocal pending, compressor
            if message["type"] == "http.response.start":
                pending = message
                return
            if message["type"] != "http.response.body":
                await send(message)
                return
            body, more = message.get("body", b""), message.get("more_body", False)
            if pending is not None:
                start, pending = pending, None
                headers = MutableHeaders(raw=start["headers"])
                if start.get("status") != 200 or not _compressible(headers) or (not more and len(body) < _COMPRESS_MIN_BYTES):
                    await send(start)
                    await send(message)
                    return
                compressor = zlib.compressobj(6, zlib.DEFLATED, 31)
                headers["Content-Encoding"] = "gzip"
                headers.add_vary_header("Accept-Encoding")
                for name in ("content-length", "accept-ranges"):
                    if name in headers:
                        del headers[name]
                data = compressor.compress(body) + (b"" if more else compressor.flush())
                if not more:
                    headers["Content-Length"] = str(len(data))
                await send(start)
                await send({"type": "http.response.body", "body": data, "more_body": more})
                return
            if compressor is None:
                await send(message)
                return
            data = compressor.compress(body) + (b"" if more else compressor.flush())
            await send({"type": "http.response.body", "body": data, "more_body": more})
        await self.app(scope, receive, wrapped)
app.mount("/assets", StaticFiles(directory=Path(__file__).parent / "static"), name="assets")
system.APP_VERSION = app.version
for _mod in (system, downloads, sync, sites, playlists, search, selection, history, films, home, picks, timeline, images, logs, backups, completion):
    app.include_router(_mod.router)
@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    errors = [
        {
            "loc": list(err.get("loc") or ()),
            "msg": sanitize_sensitive_text(str(err.get("msg") or "请求参数无效"), 200),
            "type": str(err.get("type") or "value_error"),
        }
        for err in exc.errors()
    ]
    return JSONResponse({"detail": errors}, status_code=422)
@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    detail = sanitize_sensitive_text(exc.detail, 500) if isinstance(exc.detail, str) else exc.detail
    return JSONResponse({"detail": detail}, status_code=exc.status_code, headers=getattr(exc, "headers", None))
@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    event_logger().error(f"unhandled_server_error: {request.method} {request.url.path}", exc_info=exc)
    return JSONResponse({"detail": "系统内部错误，请稍后重试"}, status_code=500)
def _token_failure_rate_limited(client_ip: str = "unknown") -> bool:
    now = time.monotonic()
    if len(_token_failure_by_ip) > _MAX_TRACKED_FAILURE_IPS:
        for ip in [k for k, ts in _token_failure_by_ip.items() if not ts or now - ts[-1] > TOKEN_FAILURE_WINDOW_SECONDS]:
            _token_failure_by_ip.pop(ip, None)
    failures = _token_failure_by_ip.setdefault(client_ip, [])
    while failures and now - failures[0] > TOKEN_FAILURE_WINDOW_SECONDS:
        failures.pop(0)
    if len(failures) >= TOKEN_FAILURE_LIMIT:
        return True
    failures.append(now)
    return False
@app.middleware("http")
async def request_size_middleware(request: Request, call_next):  # type: ignore[no-untyped-def]
    limit = MAX_IMPORT_HTTP_BODY_BYTES if request.url.path in IMPORT_ROUTE_PATHS else MAX_REQUEST_BODY_BYTES
    cl = request.headers.get("content-length")
    if cl is None:
        if request.method not in {"GET", "HEAD", "DELETE", "OPTIONS"}:
            return JSONResponse({"detail": "请求必须声明 Content-Length"}, status_code=411)
    else:
        try:
            length = int(cl)
        except ValueError:
            return JSONResponse({"detail": "请求体长度无效"}, status_code=400)
        if length < 0:
            return JSONResponse({"detail": "请求体长度无效"}, status_code=400)
        if length > limit:
            return JSONResponse({"detail": "请求体过大"}, status_code=413)
    return await call_next(request)
@app.middleware("http")
async def access_token_middleware(request: Request, call_next):  # type: ignore[no-untyped-def]
    if not access_token_required():
        return await call_next(request)
    path = request.url.path
    if path in AUTH_EXEMPT_PATHS or path.startswith("/assets/") or path.startswith("/api/sync/events/"):
        return await call_next(request)
    if access_token_strength_enforced() and not access_token_is_strong():
        return JSONResponse({"detail": "服务端访问令牌强度不足，请更换至少 32 个字符的随机令牌"}, status_code=503)
    if is_signed_media_path(path) and media_signature_matches(path, request.query_params.get("expires"), request.query_params.get("signature")):
        return await call_next(request)
    provided = extract_access_token(request.headers.get("authorization"), request.headers.get("x-autolist-token"))
    if not token_matches(provided, access_token()):
        if _token_failure_rate_limited(request.client.host if request.client else "unknown"):
            return JSONResponse({"detail": "尝试过于频繁，请稍后再试"}, status_code=429)
        return JSONResponse({"detail": "需要有效的访问令牌"}, status_code=401)
    return await call_next(request)
@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):  # type: ignore[no-untyped-def]
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/assets/ui/assets/") and response.status_code == 200:
        response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
    elif path.startswith("/assets/"):
        response.headers.setdefault("Cache-Control", "no-cache")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'",
    )
    return response
app.add_middleware(TextCompressionMiddleware)
