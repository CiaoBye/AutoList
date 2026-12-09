"""统一同步：把 Transmission、MoviePilot、Emby 三方的最新情况对齐到片单影片。"""
from __future__ import annotations
import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from ..clients import EmbyClient, MoviePilotClient, TransmissionClient
from ..config import settings
from ..database import connect
from ..logs import event_logger
from ..queries import downloads as download_queries
from ..queries import films as film_queries
from ..queries.search import insert_search_task, item_in_active_search
from ..queries.sites import searchable_site_ids
from ..security import safe_error, sanitize_sensitive_text
from ..tasks import SEARCH
from ..util import utc_now
from .completion import scan_collections
from .downloads import enrich_torrent_media, identify_torrents
from .films import clear_stale_candidates, items_with_usable_candidates, project_films, replaced_stalled_torrents
from .history import organize_failures
from .identity import verify_waiting_identities
from .library import library_recheck_due, recheck_library_states, sync_watch_state, watch_sync_due
from .recognition import backfill_chinese_titles
from .search import begin_search_task_slot, fetch_downloads_now, invalidate_downloads_snapshot, run_search
from .sites import test_site_config
SYNC_INTERVAL_SECONDS = 120.0
KICK_MIN_GAP_SECONDS = 30.0
SOURCE_TIMEOUT_SECONDS = 15.0
IDENTIFY_TIMEOUT_SECONDS = 25.0
SOURCES = ("transmission", "moviepilot", "emby")
SITE_RETEST_MINUTES = 10
SITE_RETEST_PER_RUN = 3
STALLED_RESEARCH_PER_RUN = 3
STALLED_RESEARCH_COOLDOWN = timedelta(hours=24)
WAITING_RESEARCH_PER_RUN = 2
_inflight: asyncio.Task[dict[str, Any]] | None = None
_last_started: float | None = None
_last_result: dict[str, Any] | None = None
_background: set[asyncio.Task[Any]] = set()
def _source(configured: bool, ok: bool, message: str | None = None) -> dict[str, Any]:
    return {"configured": configured, "ok": ok, "checked_at": utc_now(), "message": message}
def _failed(name: str, exc: Exception) -> dict[str, Any]:
    return _source(True, False, sanitize_sensitive_text(f"无法读取 {name}：{safe_error(exc)}", 200))
async def _check_transmission() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not TransmissionClient().base_url:
        return _source(False, False, "未配置 Transmission"), []
    try:
        return _source(True, True), await fetch_downloads_now()
    except Exception as exc:
        reason = "读取超时" if isinstance(exc, TimeoutError) or not str(exc) else safe_error(exc)
        return _source(True, False, f"无法读取 Transmission 的下载列表：{reason}"), []
async def _check_moviepilot() -> dict[str, Any]:
    if not settings.mp_base_url or not settings.mp_api_key:
        return _source(False, False, "未配置 MoviePilot")
    try:
        await asyncio.wait_for(MoviePilotClient().transfer_history(1, 1), timeout=SOURCE_TIMEOUT_SECONDS)
        return _source(True, True)
    except Exception as exc:
        return _failed("MoviePilot", exc)
async def _check_emby() -> dict[str, Any]:
    if not settings.emby_base_url or not settings.emby_api_key:
        return _source(False, False, "未配置 Emby")
    try:
        await asyncio.wait_for(EmbyClient().check(), timeout=SOURCE_TIMEOUT_SECONDS)
        return _source(True, True)
    except Exception as exc:
        return _failed("Emby", exc)
def _known_hashes() -> set[str]:
    with connect() as conn:
        rows = conn.execute("SELECT submission_hash FROM download_history WHERE success=1 AND submission_hash IS NOT NULL").fetchall()
    return {h for r in rows if (h := str(r[0]).strip().casefold())}
async def retest_failing_sites() -> int:
    if SEARCH.active_count():
        return 0
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM pt_sites WHERE enabled=1 AND ((search_enabled=1 AND last_status IN ('error','empty')) OR auto_paused_at IS NOT NULL) "
            "AND (last_tested_at IS NULL OR datetime(last_tested_at) < datetime('now', ?)) ORDER BY last_tested_at LIMIT ?",
            (f"-{SITE_RETEST_MINUTES} minutes", SITE_RETEST_PER_RUN),
        ).fetchall()
    recovered = 0
    for row in rows:
        try:
            result = await asyncio.wait_for(test_site_config(dict(row)), timeout=45)
        except Exception as exc:
            event_logger().warning("sync_site_retest_failed", extra={"site": str(row["name"]), "error": safe_error(exc)})
            continue
        if result["ok"]:
            recovered += 1
            event_logger().info("sync_site_recovered", extra={"site": str(row["name"]), "detail": f"站点【{row['name']}】重新检测正常"})
    return recovered
async def remove_replaced_stalled(pending: list[dict[str, Any]], torrents: list[dict[str, Any]]) -> int:
    if not (replaced := await replaced_stalled_torrents(pending, torrents)):
        return 0
    client, removed = TransmissionClient(), 0
    for keep_data in (True, False):
        if not (group := [e for e in replaced if e["keep_data"] is keep_data]):
            continue
        try:
            await asyncio.wait_for(client.remove_torrents([e["hash"] for e in group], delete_data=not keep_data), timeout=20)
        except Exception as exc:
            event_logger().warning("sync_stalled_remove_failed", extra={"error": safe_error(exc)})
            continue
        removed += len(group)
        for entry in group:
            event_logger().info("sync_stalled_removed", extra={"hash": entry["hash"][:8], "detail": f"已删除被新资源取代的停滞任务：{sanitize_sensitive_text(entry['name'], 120)}"})
    if removed:
        invalidate_downloads_snapshot()
    return removed
async def sync_hr_tags(torrents: list[dict[str, Any]]) -> int:
    if not torrents or not (settings.mp_base_url and settings.mp_api_key):
        return 0
    with connect() as conn:
        hr_hashes = download_queries.submitted_hr_hashes(conn)
    if not hr_hashes:
        return 0
    missing = [
        th for t in torrents
        if (th := str(t.get("hashString") or "").strip().casefold()) in hr_hashes
        and not any(str(lb).strip().casefold() == "hr" for lb in (t.get("labels") or ()))
    ][:10]
    if not missing:
        return 0
    client = MoviePilotClient()
    try:
        downloader = await asyncio.wait_for(client.transmission_downloader(), timeout=10)
    except Exception as exc:
        event_logger().warning("sync_hr_tag_failed", extra={"error": safe_error(exc)})
        return 0
    tagged = 0
    for th in missing:
        try:
            if await asyncio.wait_for(client.tag_torrent(th, ["HR"], downloader=downloader), timeout=10):
                tagged += 1
        except Exception as exc:
            event_logger().warning("sync_hr_tag_failed", extra={"hash": th[:8], "error": safe_error(exc)})
    if tagged:
        invalidate_downloads_snapshot()
        event_logger().info("sync_hr_tags_applied", extra={"count": tagged, "detail": f"已为 {tagged} 个 H&R 种子补打 HR 标签"})
    return tagged
def _recently_researched(conn: Any) -> set[int]:
    cutoff = (datetime.now(timezone.utc) - STALLED_RESEARCH_COOLDOWN).isoformat()
    ids: set[int] = set()
    for row in conn.execute("SELECT item_ids_json FROM search_tasks WHERE trigger='stalled' AND created_at>=?", (cutoff,)).fetchall():
        try:
            ids.update(int(v) for v in json.loads(row["item_ids_json"] or "[]"))
        except (TypeError, ValueError):
            continue
    return ids
def _start_film_search(item: dict[str, Any], trigger: str) -> bool | None:
    item_id = int(item["id"])
    try:
        with connect() as conn:
            begin_search_task_slot(conn)
            if not (site_ids := searchable_site_ids(conn)):
                return False
            rank = int(item.get("rank_no") or 0)
            task_id = insert_search_task(conn, item["playlist_id"], range_start=rank, range_end=rank, trigger=trigger, site_ids=site_ids, item_ids=[item_id])
    except Exception as exc:
        event_logger().info("sync_auto_search_skipped", extra={"error": safe_error(exc)})
        return None
    SEARCH.start(task_id, run_search(task_id))
    prefix = "下载停滞且没有可用候选，已自动重新寻片：" if trigger == "stalled" else "等待资源的影片到了复查时间，已自动重新寻片："
    event_logger().info("sync_stalled_research" if trigger == "stalled" else "sync_waiting_research", extra={"detail": prefix + sanitize_sensitive_text(str(item.get("original_title") or ""), 80), "task_id": task_id})
    return True
async def research_stalled(projected: list[dict[str, Any]], pending: list[dict[str, Any]]) -> int:
    if not (stalled := {f["id"] for f in projected if f["status"] == "downloading" and "download_stalled" in f["issues"]}):
        return 0
    items = [i for i in pending if i["id"] in stalled]
    usable, started = items_with_usable_candidates(items), 0
    for item in items:
        if started >= STALLED_RESEARCH_PER_RUN:
            break
        iid = int(item["id"])
        if iid in usable:
            continue
        with connect() as conn:
            if iid in _recently_researched(conn) or item_in_active_search(conn, item["playlist_id"], iid):
                continue
        if _start_film_search(item, "stalled") is not True:
            break
        started += 1
    return started
async def research_waiting(projected: list[dict[str, Any]], pending: list[dict[str, Any]]) -> int:
    now = datetime.now(timezone.utc).isoformat()
    missing = {f["id"] for f in projected if f["status"] == "missing"}
    due = sorted((i for i in pending if i["id"] in missing and i.get("next_search_at") and str(i["next_search_at"]) <= now), key=lambda i: str(i["next_search_at"]))
    started = 0
    for item in due:
        if started >= WAITING_RESEARCH_PER_RUN:
            break
        with connect() as conn:
            if item_in_active_search(conn, item["playlist_id"], int(item["id"])):
                continue
        if _start_film_search(item, "waiting") is not True:
            break
        started += 1
    return started
def _pending_films() -> list[dict[str, Any]]:
    with connect() as conn:
        return [i for i in film_queries.playlist_items(conn, None) if i.get("library_state") != "in_library"]
async def _run() -> dict[str, Any]:
    started, sources = time.monotonic(), {}
    tx_res, sources["moviepilot"], sources["emby"] = await asyncio.gather(_check_transmission(), _check_moviepilot(), _check_emby(), return_exceptions=True)
    sources["transmission"], torrents = (_failed("Transmission", tx_res), []) if isinstance(tx_res, BaseException) else tx_res  # type: ignore[arg-type]
    for name, label in (("moviepilot", "MoviePilot"), ("emby", "Emby")):
        if isinstance(sources[name], BaseException):
            sources[name] = _failed(label, sources[name])  # type: ignore[arg-type]
    async def step(name: str, work: Any, default: Any = None) -> Any:
        try:
            return await work
        except Exception as exc:
            event_logger().warning("sync_step_failed", extra={"stage": name, "error": safe_error(exc)})
            return default
    if sources["moviepilot"]["ok"]:
        await step("organize_failures", organize_failures(force=True))
    if torrents and sources["moviepilot"]["ok"]:
        await step("sync_hr_tags", sync_hr_tags(torrents), 0)
        known = _known_hashes()
        unknown = [t for t in torrents if str(t.get("hashString") or "").strip().casefold() not in known]
        try:
            await asyncio.wait_for(identify_torrents(unknown), timeout=IDENTIFY_TIMEOUT_SECONDS)
            await asyncio.wait_for(enrich_torrent_media([str(t.get("hashString") or "").strip().casefold() for t in unknown]), timeout=IDENTIFY_TIMEOUT_SECONDS)
        except Exception as exc:
            event_logger().warning("sync_identify_failed", extra={"error": safe_error(exc)})
    try:
        await retest_failing_sites()
    except Exception as exc:
        event_logger().warning("sync_site_retest_failed", extra={"error": safe_error(exc)})
    arrived = removed = 0
    if cleared := await step("clear_stale", asyncio.to_thread(clear_stale_candidates), 0):
        event_logger().info("sync_stale_candidates_cleared", extra={"detail": f"{cleared} 部影片的候选超过 7 天没选定，已自动清除，回到缺片"})
    pending: list[dict[str, Any]] = await step("load_pending", asyncio.to_thread(_pending_films), [])
    if sources["transmission"]["ok"]:
        removed = await step("remove_stalled", remove_replaced_stalled(pending, torrents), 0)
    projected = await step("project", project_films(pending), [])
    if sources["transmission"]["ok"]:
        await step("research_stalled", research_stalled(projected, pending))
    await step("research_waiting", research_waiting(projected, pending))
    waiting_ids = {f["id"] for f in projected if f["status"] == "missing" and "no_eligible" in f["issues"]}
    flagged = await step("verify_identity", verify_waiting_identities([i for i in pending if i["id"] in waiting_ids]), 0)
    if localized := await step("localize_titles", backfill_chinese_titles(), 0):
        event_logger().info("sync_titles_localized", extra={"detail": f"{localized} 部影片的 TMDB 简体中文片名为空，已改用新加坡 / 香港 / 台湾的中文译名"})
    if flagged:
        event_logger().info("sync_identity_flagged", extra={"detail": f"{flagged} 部等待资源的影片 TMDB 识别可能有误，已标记，请核对"})
    downloading_ids = [f["id"] for f in projected if f["status"] == "downloading"]
    if sources["emby"]["ok"]:
        arrived += await step("recheck_downloading", recheck_library_states(downloading_ids), 0)
        if library_recheck_due():
            arrived += await step("recheck_all", recheck_library_states(), 0)
    await step("completion_scan", scan_collections(), 0)
    if sources["emby"]["ok"] and watch_sync_due():
        await step("watch_sync", sync_watch_state(), 0)
    if arrived:
        event_logger().info("sync_library_arrived", extra={"detail": f"同步：{arrived} 部影片已入馆", "total": arrived})
    return {"ran_at": utc_now(), "duration_ms": int((time.monotonic() - started) * 1000), "sources": sources, "downloading": len(downloading_ids), "arrived": arrived, "removed": removed}
async def reconcile() -> dict[str, Any]:
    global _inflight, _last_started, _last_result
    loop = asyncio.get_running_loop()
    if _inflight is None or _inflight.done() or _inflight.get_loop() is not loop:
        _last_started = time.monotonic()
        _inflight = loop.create_task(_run())
    _last_result = await asyncio.shield(_inflight)
    return _last_result
def running() -> bool:
    return _inflight is not None and not _inflight.done()
async def wait() -> None:
    if _inflight is not None and not _inflight.done():
        await asyncio.wait({_inflight})
def sync_due() -> bool:
    return _last_started is None or time.monotonic() - _last_started >= SYNC_INTERVAL_SECONDS
def kick() -> None:
    if (_inflight is not None and not _inflight.done()) or (_last_started is not None and time.monotonic() - _last_started < KICK_MIN_GAP_SECONDS):
        return
    async def run() -> None:
        try:
            await reconcile()
        except Exception as exc:
            event_logger().warning("sync_kick_failed", extra={"error": safe_error(exc)})
    task = asyncio.get_running_loop().create_task(run())
    _background.add(task)
    task.add_done_callback(_background.discard)
def status() -> dict[str, Any]:
    return {"running": running(), "last": _last_result, "interval_seconds": int(SYNC_INTERVAL_SECONDS)}
