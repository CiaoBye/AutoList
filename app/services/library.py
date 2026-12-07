"""Emby library scan orchestration."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from ..clients import EmbyClient
from ..config import settings
from ..database import connect
from ..domain.titles import canonical_item_title, canonical_item_year
from ..logs import event_logger
from ..queries import films as film_queries
from ..security import safe_error
from ..tasks import update_task_row
from ..util import rows_to_dicts

LIBRARY_RECHECK_INTERVAL_SECONDS = 5 * 60
LIBRARY_RECHECK_LIMIT = 300
OWNED_RECHECK_LIMIT = 60
OWNED_RECHECK_AGE = timedelta(days=1)
OWNED_MISS_CONFIRM_SECONDS = 3600
WATCH_SYNC_SECONDS = 15 * 60
_owned_misses: dict[int, float] = {}
_last_recheck_monotonic: float | None = None
_last_watch_sync: float | None = None
_background_rechecks: set[asyncio.Task[int]] = set()


async def library_details(
    emby: EmbyClient, title: str, year: int | None, tmdb_id: int | None = None, imdb_id: str | None = None, *, raise_errors: bool = False,
) -> tuple[str, str | None, str | None]:
    try:
        lib_state, item = await emby.library_match(title, year, tmdb_id, imdb_id)
        if lib_state not in {"in_library", "strm", "not_found", "unknown"}:
            return "unknown", None, None
        item_id = str(item.get("Id") or "") or None if item else None
        image_tag = str((item.get("ImageTags") or {}).get("Primary") or "") or None if item else None
        return lib_state, item_id, image_tag
    except Exception:
        if raise_errors:
            raise
        return "unknown", None, None


async def hydrate_recent_emby_posters(items: list[dict[str, Any]]) -> None:
    if not items or not settings.emby_base_url or not settings.emby_api_key:
        return
    emby, sem = EmbyClient(), asyncio.Semaphore(3)

    async def hydrate(item: dict[str, Any]) -> None:
        if item.get("emby_item_id") or item.get("library_state") not in {"in_library", "strm"}:
            return
        async with sem:
            _, emby_item_id, image_tag = await library_details(
                emby, item.get("tmdb_title") or item.get("chinese_title") or item["original_title"],
                item.get("tmdb_year") or item.get("year"), item.get("tmdb_id"), item.get("tmdb_imdb_id") or item.get("imdb_id"),
            )
        if not emby_item_id:
            return
        item["emby_item_id"], item["emby_image_tag"] = emby_item_id, image_tag
        with connect() as conn:
            conn.execute("UPDATE playlist_items SET emby_item_id=?,emby_image_tag=? WHERE id=?", (emby_item_id, image_tag, item["id"]))

    await asyncio.gather(*(hydrate(item) for item in items))


def library_recheck_due() -> bool:
    return _last_recheck_monotonic is None or time.monotonic() - _last_recheck_monotonic >= LIBRARY_RECHECK_INTERVAL_SECONDS


def kick_library_recheck() -> None:
    if not library_recheck_due():
        return

    async def run() -> int:
        try:
            return await recheck_library_states()
        except Exception as exc:
            event_logger().warning("library_recheck_failed", extra={"error": safe_error(exc)})
            return 0

    task = asyncio.get_running_loop().create_task(run())
    _background_rechecks.add(task)
    task.add_done_callback(_background_rechecks.discard)


async def recheck_library_states(item_ids: list[int] | None = None) -> int:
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
            cutoff, now = (datetime.now(timezone.utc) - OWNED_RECHECK_AGE).isoformat(), time.monotonic()
            items += [
                i for i in film_queries.films_owned_due(conn, OWNED_RECHECK_LIMIT, cutoff)
                if now - _owned_misses.get(int(i["id"]), -OWNED_MISS_CONFIRM_SECONDS) >= OWNED_MISS_CONFIRM_SECONDS
            ]
    if not items:
        return 0
    emby, sem, arrived = EmbyClient(), asyncio.Semaphore(3), 0

    async def inspect(item: dict[str, Any]) -> None:
        nonlocal arrived
        async with sem:
            imdb = item["tmdb_imdb_id"] or item["imdb_id"]
            lib_state, emby_item_id, image_tag = await library_details(emby, canonical_item_title(item), canonical_item_year(item), item["tmdb_id"], imdb)
            facts = await library_facts(emby, item["tmdb_id"], imdb) if lib_state == "in_library" else None
        if lib_state == "unknown":
            return
        iid = int(item["id"])
        if item.get("library_state") == "in_library" and lib_state != "in_library" and iid not in _owned_misses:
            _owned_misses[iid] = time.monotonic()
            return
        _owned_misses.pop(iid, None)
        arrived += lib_state == "in_library" and item.get("library_state") != "in_library"
        with connect() as conn:
            film_queries.save_library_state(conn, iid, lib_state, emby_item_id, image_tag, facts)

    await asyncio.gather(*(inspect(item) for item in items))
    return arrived


def update_library_task(task_id: int, **values: Any) -> None:
    update_task_row("library_scan_tasks", {"status", "completed", "in_library", "strm", "error_message"}, task_id, "无效的入库任务字段", **values)


def summarize_versions(versions: list[dict[str, Any]]) -> dict[str, Any]:
    tiers = [v["tier"] for v in versions if v.get("tier")]
    sizes = [int(v["size"]) for v in versions if v.get("size")]
    return {"tier": max(tiers) if tiers else None, "size": sum(sizes) if sizes else None, "copies": len(versions)}


async def library_facts(emby: EmbyClient, tmdb_id: Any, imdb_id: Any) -> dict[str, Any] | None:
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
        sem, emby, by_id = asyncio.Semaphore(6), EmbyClient(), {int(i["id"]): i for i in items}

        async def inspect(item: dict[str, Any]) -> tuple[int, str, str | None, str | None, str | None, dict[str, Any] | None]:
            async with sem:
                try:
                    imdb = item["tmdb_imdb_id"] or item["imdb_id"]
                    lib_state, emby_item_id, image_tag = await library_details(
                        emby, canonical_item_title(item), canonical_item_year(item), item["tmdb_id"], imdb, raise_errors=True,
                    )
                    facts = await library_facts(emby, item["tmdb_id"], imdb) if lib_state == "in_library" else None
                    return int(item["id"]), lib_state, emby_item_id, image_tag, None, facts
                except Exception as exc:
                    return int(item["id"]), "unknown", None, None, safe_error(exc), None

        completed = in_library = strm = 0
        errors: list[str] = []
        for future in asyncio.as_completed([inspect(item) for item in items]):
            item_id, lib_state, emby_item_id, image_tag, err, facts = await future
            completed += 1
            in_library += lib_state == "in_library"
            strm += lib_state == "strm"
            if err:
                rank = by_id[item_id].get("rank_no") if item_id in by_id else item_id
                errors.append(f"#{rank} {err}")
            with connect() as conn:
                film_queries.save_library_state(conn, item_id, lib_state, emby_item_id, image_tag, facts)
            update_library_task(task_id, completed=completed, in_library=in_library, strm=strm)
        status = ("failed" if len(errors) == len(items) else "partial") if errors else "completed"
        update_library_task(
            task_id, status=status, completed=completed, in_library=in_library, strm=strm,
            **({"error_message": "；".join(errors[:8])[:500]} if errors else {}),
        )
        try:
            await sync_watch_state()
        except Exception as exc:
            event_logger().warning("watch_sync_failed", extra={"error": safe_error(exc)})
    except asyncio.CancelledError:
        update_library_task(task_id, status="cancelled")
        raise
    except Exception as exc:
        update_library_task(task_id, status="failed", error_message=safe_error(exc))


def watch_sync_due() -> bool:
    return _last_watch_sync is None or time.monotonic() - _last_watch_sync >= WATCH_SYNC_SECONDS


async def sync_watch_state() -> int:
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
