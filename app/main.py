"""AutoList FastAPI entrypoint: middleware, routers, and application lifespan."""

from __future__ import annotations

import asyncio
import os
import zlib
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import state
from .api import downloads as download_routes
from .api import sync as sync_routes
from .api import films as film_routes
from .api import history as history_routes
from .api import home as home_routes
from .api import images as image_routes
from .api import backups as backup_routes
from .api import completion as completion_routes
from .api import logs as log_routes
from .api import picks as pick_routes
from .api import playlists as playlist_routes
from .api import search as search_routes
from .api import selection as selection_routes
from .api import sites as site_routes
from .api import system as system_routes
from .api import timeline as timeline_routes
from .config import (
    APP_VERSION,
    access_token,
    access_token_is_strong,
    access_token_required,
    access_token_strength_enforced,
    load_runtime_settings,
)
from .database import cleanup_old_data, connect, initialize
from .logs import configure_logging, event_logger
from .security import extract_access_token, is_signed_media_path, media_signature_matches, sanitize_sensitive_text, token_matches
from .schemas import MAX_IMPORT_JSON_BYTES
from .state import AUTH_EXEMPT_PATHS
from .services.automation import sync_scheduler
from .tasks import recover_after_restart
from .clients import close_search_clients
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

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


_ENABLE_DOCS = os.getenv("AUTOLIST_ENABLE_DOCS", "").strip().lower() == "true"

app = FastAPI(
    title="AutoList",
    version=APP_VERSION,
    lifespan=lifespan,
    docs_url="/docs" if _ENABLE_DOCS else None,
    redoc_url="/redoc" if _ENABLE_DOCS else None,
    openapi_url="/openapi.json" if _ENABLE_DOCS else None,
)
# 只压缩文本类响应（界面脚本、样式、HTML、接口 JSON、SVG）；图片等已压缩的内容按响应的 content-type 判断后原样传输，
# 不按路径猜（海报接口有 /poster、/tmdb-poster、/fanart-poster 等多种写法）。
_COMPRESSIBLE_TYPES = ("text/", "application/json", "application/javascript", "application/manifest+json",
                       "application/xml", "image/svg+xml")
_COMPRESS_MIN_BYTES = 1024


def _compressible(headers: MutableHeaders) -> bool:
    content_type = headers.get("content-type", "").lower()
    return (
        "content-encoding" not in headers
        and content_type.startswith(_COMPRESSIBLE_TYPES)
        and not content_type.startswith("text/event-stream")
    )


class TextCompressionMiddleware:
    """文本类响应用 gzip 传输（压缩后约为原来的三成）；其余原样传输。支持分块发送的文件响应。"""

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
                pending = message  # 等第一块正文到了，才知道要不要压缩
                return
            if message["type"] != "http.response.body":
                await send(message)
                return
            body: bytes = message.get("body", b"")
            more: bool = message.get("more_body", False)
            if pending is not None:
                start, pending = pending, None
                headers = MutableHeaders(raw=start["headers"])
                # 只压完整的 200 响应：206 分段、304 等照原样，免得 Content-Range 与压缩后的正文对不上。
                if start.get("status") != 200 or not _compressible(headers) or (not more and len(body) < _COMPRESS_MIN_BYTES):
                    await send(start)
                    await send(message)
                    return
                compressor = zlib.compressobj(6, zlib.DEFLATED, 31)  # 31：gzip 格式
                headers["Content-Encoding"] = "gzip"
                headers.add_vary_header("Accept-Encoding")
                for name in ("content-length", "accept-ranges"):
                    if name in headers:
                        del headers[name]
                data = compressor.compress(body)
                if not more:
                    data += compressor.flush()
                    headers["Content-Length"] = str(len(data))
                await send(start)
                await send({"type": "http.response.body", "body": data, "more_body": more})
                return
            if compressor is None:
                await send(message)
                return
            data = compressor.compress(body)
            if not more:
                data += compressor.flush()
            await send({"type": "http.response.body", "body": data, "more_body": more})

        await self.app(scope, receive, wrapped)


app.mount("/assets", StaticFiles(directory=Path(__file__).parent / "static"), name="assets")
system_routes.APP_VERSION = app.version

app.include_router(system_routes.router)
app.include_router(download_routes.router)
app.include_router(sync_routes.router)
app.include_router(site_routes.router)
app.include_router(playlist_routes.router)
app.include_router(search_routes.router)
app.include_router(selection_routes.router)
app.include_router(history_routes.router)
app.include_router(film_routes.router)
app.include_router(home_routes.router)
app.include_router(pick_routes.router)
app.include_router(timeline_routes.router)
app.include_router(image_routes.router)
app.include_router(log_routes.router)
app.include_router(backup_routes.router)
app.include_router(completion_routes.router)


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    detail = exc.detail
    if isinstance(detail, str):
        detail = sanitize_sensitive_text(detail, 500)
    return JSONResponse(
        {"detail": detail},
        status_code=exc.status_code,
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    event_logger().error(f"unhandled_server_error: {request.method} {request.url.path}", exc_info=exc)
    return JSONResponse(
        {"detail": "系统内部错误，请稍后重试"},
        status_code=500,
    )

# 请求体上限。片单导入的字段上限来自 ImportPayload：xlsx_base64 最多
# 50,000,000 个 ASCII 字符，csv_text 最多 20,000,000 个 Unicode 字符。
# JSON 字符串在 HTTP 层可能使用 \uXXXX 转义；按 UTF-16 surrogate pair 的
# 最坏情况预留 12 字节/字符，再加 JSON 包装开销，确保 HTTP 限制不会比
# Schema 更窄。这个较大的上限只对两个导入路由生效。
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


def _token_failure_rate_limited(client_ip: str = "unknown") -> bool:
    """按客户端 IP 限制令牌失败尝试频率，防止单个攻击者枚举或造成全局 DoS。"""
    import time

    now = time.monotonic()
    if len(_token_failure_by_ip) > _MAX_TRACKED_FAILURE_IPS:
        stale_ips = [
            ip for ip, timestamps in _token_failure_by_ip.items()
            if not timestamps or now - timestamps[-1] > TOKEN_FAILURE_WINDOW_SECONDS
        ]
        for ip in stale_ips:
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
    """拒绝声明过大的请求体，避免未认证请求耗尽内存（审计 3-14）。"""
    body_limit = MAX_IMPORT_HTTP_BODY_BYTES if request.url.path in IMPORT_ROUTE_PATHS else MAX_REQUEST_BODY_BYTES
    content_length = request.headers.get("content-length")
    if content_length is None:
        # chunked/无长度请求绕过 Content-Length 检查（审计 POST-006）：
        # 非 GET/HEAD 且带 body 的请求必须声明长度，避免 Starlette 全量缓冲。
        if request.method not in {"GET", "HEAD", "DELETE", "OPTIONS"}:
            return JSONResponse({"detail": "请求必须声明 Content-Length"}, status_code=411)
    else:
        try:
            declared_length = int(content_length)
            if declared_length < 0:
                return JSONResponse({"detail": "请求体长度无效"}, status_code=400)
            if declared_length > body_limit:
                return JSONResponse({"detail": "请求体过大"}, status_code=413)
        except ValueError:
            return JSONResponse({"detail": "请求体长度无效"}, status_code=400)
    return await call_next(request)


@app.middleware("http")
async def access_token_middleware(request: Request, call_next):  # type: ignore[no-untyped-def]
    if not access_token_required():
        return await call_next(request)
    path = request.url.path
    # 健康检查与静态入口公开；所有受保护路径必须先通过强令牌检查，再考虑签名媒体豁免。
    # 三方推送事件的路径用自己的事件密钥校验（见 api/sync.py）。
    if path in AUTH_EXEMPT_PATHS or path.startswith("/assets/") or path.startswith("/api/sync/events/"):
        return await call_next(request)
    if access_token_strength_enforced() and not access_token_is_strong():
        # 只返回统一提示，不泄露 configured/validation 等鉴权配置细节（审计 3-12）。
        return JSONResponse(
            {"detail": "服务端访问令牌强度不足，请更换至少 32 个字符的随机令牌"},
            status_code=503,
        )
    signed_media = (
        is_signed_media_path(path)
        and media_signature_matches(
            path, request.query_params.get("expires"), request.query_params.get("signature"),
        )
    )
    if signed_media:
        return await call_next(request)
    provided = extract_access_token(request.headers.get("authorization"), request.headers.get("x-autolist-token"))
    if not token_matches(provided, access_token()):
        client_ip = request.client.host if request.client else "unknown"
        if _token_failure_rate_limited(client_ip):
            return JSONResponse({"detail": "尝试过于频繁，请稍后再试"}, status_code=429)
        return JSONResponse({"detail": "需要有效的访问令牌"}, status_code=401)
    return await call_next(request)


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):  # type: ignore[no-untyped-def]
    """Defense-in-depth headers; the frontend inlines style attributes so
    style-src needs 'unsafe-inline', but scripts stay 'self'-only.
    """
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/assets/ui/assets/") and response.status_code == 200:
        # Vite 产物的文件名带内容哈希，内容变了地址就变：可以长期缓存，打开页面不必逐个回源确认。
        response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
    elif path.startswith("/assets/"):
        # 其余静态文件（图标、清单）地址不带版本号：no-cache 仍可缓存，只是每次用 ETag 确认，未变化时返回 304。
        response.headers.setdefault("Cache-Control", "no-cache")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'",
    )
    return response


# 最后加入的在最外层：压缩的是其他中间件处理完的最终响应。
app.add_middleware(TextCompressionMiddleware)
