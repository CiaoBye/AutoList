"""共享的站点 / 搜索连接池（按超时与代理缓存 AsyncClient，复用 TCP 连接）。"""

from __future__ import annotations


import asyncio

import httpx



# 按 (timeout, proxy) 缓存模块级 AsyncClient，供搜索/检测方法复用连接池（审计 3-24）。
_search_clients: dict[tuple[float, str | None], httpx.AsyncClient] = {}


def _search_client(timeout: float, proxy: str | None = None) -> httpx.AsyncClient:
    key = (float(timeout), proxy)
    client = _search_clients.get(key)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(timeout=timeout, proxy=proxy, follow_redirects=False)
        _search_clients[key] = client
    return client


# 被换下的连接池不立刻关闭：别的请求可能还在用，过一会儿再收尾。
_retired: set[httpx.AsyncClient] = set()
RETIRE_GRACE_SECONDS = 120.0


def _open_connections(client: httpx.AsyncClient) -> int | None:
    """连接池里现有的连接数（读 httpx 内部结构，读不到就不报）。"""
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
    """连接池被占满（PoolTimeout）时换掉所有共享连接池，下次请求重建；返回换掉的数量，并留下日志。"""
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
    """兼容旧调用：连接池被占满时换掉共享连接池。"""
    retire_search_clients()


async def close_search_clients() -> None:
    """Close the shared site/search connection pools during shutdown and tests.

    The cache is intentionally process-local so search requests can reuse TCP
    connections.  Clearing only the dictionary leaves the underlying sockets
    open until garbage collection, which is especially visible as
    ``ResourceWarning`` on Python 3.14 and can retain proxy connections after
    a reload.  Remove the references first, then close each client defensively
    so one broken pool cannot prevent the remaining pools from being released.
    """
    clients = list(_search_clients.values())
    _search_clients.clear()
    for client in clients:
        try:
            await client.aclose()
        except Exception:
            continue
