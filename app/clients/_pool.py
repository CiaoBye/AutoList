"""共享的站点 / 搜索连接池与通用图片抓取辅助。"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from ..config import settings
from ..outbound import safe_request

_search_clients: dict[tuple[float, str | None], httpx.AsyncClient] = {}
_retired: set[httpx.AsyncClient] = set()
RETIRE_GRACE_SECONDS = 120.0


def tmdb_proxy() -> str | None:
    return settings.outbound_proxy_url if settings.tmdb_proxy_enabled and settings.outbound_proxy_url else None


async def fetch_image(
    url: str, *, label: str, proxy: str | None = None, timeout: float | None = None,
    params: dict[str, Any] | None = None, allow_private: bool | None = None, max_bytes: int | None = None,
) -> tuple[bytes, str]:
    kw: dict[str, Any] = {"label": label, "proxy_mode": bool(proxy)}
    if params is not None:
        kw["params"] = params
    if allow_private is not None:
        kw["allow_private"] = allow_private
    if max_bytes is not None:
        kw["max_response_bytes"] = max_bytes
    async with httpx.AsyncClient(timeout=timeout or settings.mp_timeout_seconds, follow_redirects=False, proxy=proxy) as client:
        resp = await safe_request(client, "GET", url, **kw)
        resp.raise_for_status()
    return resp.content, resp.headers.get("content-type", "image/jpeg").split(";", 1)[0]


def _search_client(timeout: float, proxy: str | None = None) -> httpx.AsyncClient:
    key = (float(timeout), proxy)
    client = _search_clients.get(key)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(timeout=timeout, proxy=proxy, follow_redirects=False)
        _search_clients[key] = client
    return client


def _open_connections(client: httpx.AsyncClient) -> int | None:
    try:
        return len(client._transport._pool.connections)  # type: ignore[attr-defined]
    except Exception:
        return None


async def _close_later(client: httpx.AsyncClient) -> None:
    await asyncio.sleep(RETIRE_GRACE_SECONDS)
    try:
        await client.aclose()
    finally:
        _retired.discard(client)


def retire_search_clients(reason: str = "PoolTimeout") -> int:
    from ..logs import event_logger

    retired = list(_search_clients.items())
    _search_clients.clear()
    counts = []
    for _key, client in retired:
        _retired.add(client)
        counts.append(_open_connections(client))
        asyncio.ensure_future(_close_later(client))
    if retired:
        event_logger().warning("search_pool_reset", extra={
            "reason": reason, "count": len(retired), "detail": f"连接池被占满，已重建 {len(retired)} 个（换下时连接数 {counts}）",
        })
    return len(retired)


async def reset_search_client(timeout: float, proxy: str | None = None) -> None:
    retire_search_clients()


async def close_search_clients() -> None:
    clients = list(_search_clients.values())
    _search_clients.clear()
    for client in clients:
        try:
            await client.aclose()
        except Exception:
            continue
