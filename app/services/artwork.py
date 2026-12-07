"""海报后台预热。"""
from __future__ import annotations
import asyncio
import time
from ..database import connect
from ..logs import event_logger
from ..security import safe_error
WARM_INTERVAL_SECONDS, WARM_START_DELAY_SECONDS, WARM_CONCURRENCY = 24 * 3600, 60, 2
_started, _last_warm = time.monotonic(), None
_background: set[asyncio.Task[None]] = set()
def warm_due() -> bool:
    now = time.monotonic()
    return now - _started >= WARM_START_DELAY_SECONDS and (_last_warm is None or now - _last_warm >= WARM_INTERVAL_SECONDS)
async def warm_posters() -> int:
    global _last_warm
    _last_warm = time.monotonic()
    from ..api.images import playlist_item_fanart_poster
    with connect() as conn:
        item_ids = [int(r[0]) for r in conn.execute("SELECT id FROM playlist_items WHERE tmdb_id IS NOT NULL ORDER BY (library_state='in_library') DESC, playlist_id, rank_no").fetchall()]
    slots = asyncio.Semaphore(WARM_CONCURRENCY)
    async def one(iid: int) -> None:
        async with slots:
            try:
                await playlist_item_fanart_poster(iid, "")
            except Exception as exc:
                event_logger().info("poster_warm_skipped", extra={"detail": f"#{iid} {safe_error(exc)}"})
    await asyncio.gather(*(one(iid) for iid in item_ids))
    return len(item_ids)
def start_warm() -> None:
    if any(not task.done() for task in _background):
        return
    async def run() -> None:
        try:
            count = await warm_posters()
            event_logger().info("poster_warmed", extra={"detail": f"海报预热完成：{count} 部影片", "total": count})
        except Exception as exc:
            event_logger().warning("poster_warm_failed", extra={"error": safe_error(exc)})
    task = asyncio.get_running_loop().create_task(run())
    _background.add(task)
    task.add_done_callback(_background.discard)
