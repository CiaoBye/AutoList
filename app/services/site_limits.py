"""站点访问频率限制。"""
from __future__ import annotations
import asyncio
import time
from collections import deque
from typing import Any
from ..util import to_float, to_int
SITE_REQUEST_GAP_SECONDS = 3.0
_site_request_times: dict[int, deque[float]] = {}
_site_rate_locks: dict[int, tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}
_site_gap_locks: dict[int, tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}
_site_last_request: dict[int, float] = {}
def _loop_lock(store: dict[int, tuple[asyncio.AbstractEventLoop, asyncio.Lock]], site_id: int) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    entry = store.get(site_id)
    if entry is None or entry[0] is not loop:
        entry = (loop, asyncio.Lock())
        store[site_id] = entry
    return entry[1]
async def _wait_for_site_gap(site_id: int, gap: float = SITE_REQUEST_GAP_SECONDS) -> None:
    async with _loop_lock(_site_gap_locks, site_id):
        if (last := _site_last_request.get(site_id)) is not None and (rem := gap - (time.monotonic() - last)) > 0:
            await asyncio.sleep(rem)
        _site_last_request[site_id] = time.monotonic()
async def wait_for_site_rate_limit(site: dict[str, Any]) -> None:
    if not (site_id := to_int(site.get("id") or 0)):
        return
    await _wait_for_site_gap(site_id, max(0.0, to_float(site.get("limit_gap")) if site.get("limit_gap") is not None else SITE_REQUEST_GAP_SECONDS))
    interval = to_float(site.get("limit_interval")) if site.get("limit_interval") is not None else 0.0
    if interval <= 0:
        return
    count = max(1, to_int(site.get("limit_count") or 1))
    async with _loop_lock(_site_rate_locks, site_id):
        history = _site_request_times.setdefault(site_id, deque())
        for _ in range(2):
            now = time.monotonic()
            while history and now - history[0] >= interval:
                history.popleft()
            if len(history) < count:
                break
            await asyncio.sleep(max(0.0, interval - (now - history[0])))
        history.append(time.monotonic())
