"""Emby library scan orchestration."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from ..clients import EmbyClient
from ..config import settings
from ..database import connect
from ..logs import event_logger
from ..domain.titles import canonical_item_title, canonical_item_year
from ..queries import films as film_queries
from ..security import safe_error
from ..util import rows_to_dicts, utc_now


async def library_details(
    emby: EmbyClient, title: str, year: int | None, tmdb_id: int | None = None, imdb_id: str | None = None,
    *, raise_errors: bool = False,
) -> tuple[str, str | None, str | None]:
    """Return ``unknown`` on lookup failure; only an explicit empty match is ``not_found``."""
    try:
        state, item = await emby.library_match(title, year, tmdb_id, imdb_id)
        if state not in {"in_library", "strm", "not_found", "unknown"}:
            return "unknown", None, None
        item_id = str(item.get("Id") or "") or None if item else None
        image_tag = str((item.get("ImageTags") or {}).get("Primary") or "") or None if item else None
        return state, item_id, image_tag
    except Exception:
        if raise_errors:
            raise
        return "unknown", None, None



async def hydrate_recent_emby_posters(items: list[dict[str, Any]]) -> None:
    """Backfill legacy Emby references for the small home-page shelf without a full rescan."""
    if not items or not settings.emby_base_url or not settings.emby_api_key:
        return
    emby = EmbyClient()
    semaphore = asyncio.Semaphore(3)

    async def hydrate(item: dict[str, Any]) -> None:
        if item.get("emby_item_id") or item.get("library_state") not in {"in_library", "strm"}:
            return
        async with semaphore:
            _, emby_item_id, image_tag = await library_details(
                emby, item.get("tmdb_title") or item.get("chinese_title") or item["original_title"],
                item.get("tmdb_year") or item.get("year"), item.get("tmdb_id"),
                item.get("tmdb_imdb_id") or item.get("imdb_id"),
            )
        if not emby_item_id:
            return
        item["emby_item_id"] = emby_item_id
        item["emby_image_tag"] = image_tag
        with connect() as conn:
            conn.execute(
                "UPDATE playlist_items SET emby_item_id=?,emby_image_tag=? WHERE id=?",
                (emby_item_id, image_tag, item["id"]),
            )

    await asyncio.gather(*(hydrate(item) for item in items))


# 还没入馆的影片定时向 Emby 复查：经 AutoList 提交或在 MoviePilot 手动下载的，整理进 Emby 后都自动入馆，
# 不必手动“刷新 Emby 状态”。每次最多查 LIBRARY_RECHECK_LIMIT 部，最久没查过的在前。
# 已入馆的影片每天复查一次（在 Emby 里删了文件、换了版本），每次顺带最多查 OWNED_RECHECK_LIMIT 部，分摊到一天里。
LIBRARY_RECHECK_INTERVAL_SECONDS = 5 * 60
LIBRARY_RECHECK_LIMIT = 300
OWNED_RECHECK_LIMIT = 60
OWNED_RECHECK_AGE = timedelta(days=1)
# 已入馆的影片查不到时先不改状态（Emby 正在重扫媒体库、硬盘暂时掉线都会查不到），隔至少一小时再查一次仍查不到才改。
# 记在进程里即可：重启后从头计，只会更保守。
OWNED_MISS_CONFIRM_SECONDS = 3600
_owned_misses: dict[int, float] = {}
_last_recheck_monotonic: float | None = None


def library_recheck_due() -> bool:
    return _last_recheck_monotonic is None or time.monotonic() - _last_recheck_monotonic >= LIBRARY_RECHECK_INTERVAL_SECONDS


_background_rechecks: set[asyncio.Task[int]] = set()


def kick_library_recheck() -> None:
    """打开首页时，若距上次复查已超过间隔，就在后台复查一次，让手动下载并整理入库的影片尽快入馆。"""
    if not library_recheck_due():
        return

    async def run() -> int:
        try:
            return await recheck_library_states()
        except Exception as exc:  # 复查失败不影响首页，保持原状态
            event_logger().warning("library_recheck_failed", extra={"error": safe_error(exc)})
            return 0

    task = asyncio.get_running_loop().create_task(run())
    _background_rechecks.add(task)
    task.add_done_callback(_background_rechecks.discard)


async def recheck_library_states(item_ids: list[int] | None = None) -> int:
    """复查尚未入馆的影片在 Emby 里的状态，返回新入馆的数量。查询失败的影片保持原状态。

    不给 ``item_ids`` 时顺带复查一批超过一天没核对的已入馆影片（含画质、体积与版本数），连续两次查不到才改为不在馆里；
    给出 ``item_ids`` 时只查这几部（如正在下载的），不影响全量复查的间隔。"""
    global _last_recheck_monotonic
    if item_ids is None:
        _last_recheck_monotonic = time.monotonic()
    elif not item_ids:
        return 0
    if not settings.emby_base_url or not settings.emby_api_key:
        return 0
    with connect() as conn:
        items = film_queries.films_awaiting_library(conn, LIBRARY_RECHECK_LIMIT, item_ids)
        if item_ids is None:
            cutoff = (datetime.now(timezone.utc) - OWNED_RECHECK_AGE).isoformat()
            now = time.monotonic()
            items += [
                item for item in film_queries.films_owned_due(conn, OWNED_RECHECK_LIMIT, cutoff)
                if now - _owned_misses.get(int(item["id"]), -OWNED_MISS_CONFIRM_SECONDS) >= OWNED_MISS_CONFIRM_SECONDS
            ]
    if not items:
        return 0
    emby = EmbyClient()
    semaphore = asyncio.Semaphore(3)
    arrived = 0

    async def inspect(item: dict[str, Any]) -> None:
        nonlocal arrived
        async with semaphore:
            state, emby_item_id, image_tag = await library_details(
                emby, canonical_item_title(item), canonical_item_year(item), item["tmdb_id"],
                item["tmdb_imdb_id"] or item["imdb_id"],
            )
            facts = await library_facts(emby, item["tmdb_id"], item["tmdb_imdb_id"] or item["imdb_id"]) if state == "in_library" else None
        if state == "unknown":
            return
        item_id = int(item["id"])
        if item.get("library_state") == "in_library" and state != "in_library":
            if item_id not in _owned_misses:
                _owned_misses[item_id] = time.monotonic()  # 第一次查不到：先记下，一小时后再确认
                return
        _owned_misses.pop(item_id, None)
        arrived += state == "in_library" and item.get("library_state") != "in_library"
        with connect() as conn:
            film_queries.save_library_state(conn, item_id, state, emby_item_id, image_tag, facts)

    await asyncio.gather(*(inspect(item) for item in items))
    return arrived


def update_library_task(task_id: int, **values: Any) -> None:
    if not set(values).issubset({"status", "completed", "in_library", "strm", "error_message"}):
        raise ValueError("无效的入库任务字段")
    values["updated_at"] = utc_now()
    assignments = ", ".join(f"{key}=?" for key in values)
    with connect() as conn:
        # Dynamic column names are restricted by the allowlist above.
        conn.execute(f"UPDATE library_scan_tasks SET {assignments} WHERE id=?", (*values.values(), task_id))  # nosec B608


def summarize_versions(versions: list[dict[str, Any]]) -> dict[str, Any]:
    """Emby 里一部影片的全部实体版本：最高画质档、总体积（字节）与版本数。"""
    tiers = [version["tier"] for version in versions if version.get("tier")]
    sizes = [int(version["size"]) for version in versions if version.get("size")]
    return {"tier": max(tiers) if tiers else None, "size": sum(sizes) if sizes else None, "copies": len(versions)}


async def library_facts(emby: EmbyClient, tmdb_id: Any, imdb_id: Any) -> dict[str, Any] | None:
    """读 Emby 里这部影片的版本并汇总；读不到（Emby 出错）返回 None，不覆盖已有记录。"""
    try:
        return summarize_versions(await emby.versions(tmdb_id, imdb_id))
    except Exception:
        return None


async def run_library_scan(task_id: int) -> None:
    try:
        with connect() as conn:
            task = conn.execute("SELECT * FROM library_scan_tasks WHERE id=?", (task_id,)).fetchone()
            if not task:
                return
            items = rows_to_dicts(conn.execute("SELECT * FROM playlist_items WHERE playlist_id=? ORDER BY rank_no", (task["playlist_id"],)).fetchall())
        update_library_task(task_id, status="running")
        semaphore = asyncio.Semaphore(6)
        emby = EmbyClient()

        async def inspect(item: dict[str, Any]) -> tuple[int, str, str | None, str | None, str | None, dict[str, Any] | None]:
            async with semaphore:
                try:
                    state, emby_item_id, image_tag = await library_details(
                        emby, canonical_item_title(item), canonical_item_year(item), item["tmdb_id"],
                        item["tmdb_imdb_id"] or item["imdb_id"], raise_errors=True,
                    )
                    facts = await library_facts(emby, item["tmdb_id"], item["tmdb_imdb_id"] or item["imdb_id"]) if state == "in_library" else None
                    return int(item["id"]), state, emby_item_id, image_tag, None, facts
                except Exception as exc:
                    # 一个影片的 Emby 请求失败不应让其他影片的结果丢失；
                    # unknown 保留在条目状态，脱敏错误汇总到任务层。
                    return int(item["id"]), "unknown", None, None, safe_error(exc), None

        completed = in_library = strm = 0
        errors: list[str] = []
        for future in asyncio.as_completed([inspect(item) for item in items]):
            item_id, state, emby_item_id, image_tag, error_message, facts = await future
            completed += 1
            in_library += state == "in_library"
            strm += state == "strm"
            if error_message:
                item = next((candidate for candidate in items if int(candidate["id"]) == item_id), None)
                rank = item.get("rank_no") if item else item_id
                errors.append(f"#{rank} {error_message}")
            with connect() as conn:
                # 读版本失败（facts 为空）时保留原有的画质、体积与版本数，不清空。
                film_queries.save_library_state(conn, item_id, state, emby_item_id, image_tag, facts)
            update_library_task(task_id, completed=completed, in_library=in_library, strm=strm)
        if errors:
            status = "failed" if len(errors) == len(items) else "partial"
            update_library_task(
                task_id, status=status, completed=completed, in_library=in_library, strm=strm,
                error_message="；".join(errors[:8])[:500],
            )
        else:
            update_library_task(task_id, status="completed", completed=completed, in_library=in_library, strm=strm)
        try:  # 入馆状态刷新后顺带对一次“看过”（出错不影响刷新结果）
            await sync_watch_state()
        except Exception as exc:
            event_logger().warning("watch_sync_failed", extra={"error": safe_error(exc)})
    except asyncio.CancelledError as _cancel:
        update_library_task(task_id, status="cancelled")
        raise
    except Exception as exc:
        update_library_task(task_id, status="failed", error_message=safe_error(exc))


# 看过的影片以 Emby 为准：同步时顺带读一次（至多每 WATCH_SYNC_SECONDS 秒一次），打开藏馆不会每次都去问 Emby。
WATCH_SYNC_SECONDS = 15 * 60
_last_watch_sync: float | None = None


def watch_sync_due() -> bool:
    return _last_watch_sync is None or time.monotonic() - _last_watch_sync >= WATCH_SYNC_SECONDS


async def sync_watch_state() -> int:
    """把 Emby 里“看过”的电影对到片单影片（按 TMDB / IMDb 编号），返回状态有变化的影片数。未入馆的影片清空。"""
    global _last_watch_sync
    tmdb_ids, imdb_ids = await EmbyClient().played_movies()
    changed = 0
    with connect() as conn:
        for row in conn.execute("SELECT id,library_state,tmdb_id,tmdb_imdb_id,imdb_id,watched FROM playlist_items").fetchall():
            if row["library_state"] != "in_library":
                new = None
            else:
                imdb = str(row["tmdb_imdb_id"] or row["imdb_id"] or "").lower()
                new = int(bool((row["tmdb_id"] and row["tmdb_id"] in tmdb_ids) or (imdb and imdb in imdb_ids)))
            if new != row["watched"]:
                conn.execute("UPDATE playlist_items SET watched=? WHERE id=?", (new, row["id"]))
                changed += 1
    _last_watch_sync = time.monotonic()
    return changed
