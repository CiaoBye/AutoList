"""待入馆清单：加入与移出候选、查看清单、统一提交到 MoviePilot。"""
from __future__ import annotations
import asyncio
import time
from typing import Any
import httpx
from fastapi import APIRouter, HTTPException
from ..candidate_policy import exclusion_overridable, short_exclusion_reason
from ..clients import EmbyClient, MoviePilotClient
from ..config import settings
from ..database import connect, json_value
from ..domain.titles import is_transmission_downloading, normalized_download_name, torrent_matches_item
from ..logs import event_logger
from ..outbound import safe_detail_url
from ..queries import selection as queries
from ..queries.sites import all_sites
from ..responses import SelectionItem, SelectionToggled, SubmitResult, SubmitStatus
from ..security import safe_error, sanitize_sensitive_text
from ..services.candidates import _decode_meta_json, is_hit_and_run_meta
from ..services.cookiecloud import with_cookie_refresh
from ..services.history import long_stalled, playlist_item_snapshot
from ..services.library import library_details
from ..services.search import _current_downloads_cached, downloads_for_submit, fetch_downloads_now, wait_for_site_rate_limit
from ..sites.engine import verify_and_refresh
from ..sites.nexusphp import is_signed_download
from ..state import forget_raw_candidate, prune_raw_candidates, raw_candidates, selection_submit_lock
from ..util import first_value, resource_fingerprint, to_int
router = APIRouter()
COOKIE_ADAPTERS = {"nexusphp", "rss"}
SITE_DELETED_REASON = "种子已被站点删除"
CONFIRM_ATTEMPTS = 3
CONFIRM_WAIT_SECONDS = 6
_PLAYLIST_FIELDS = ("imdb_id", "original_title", "chinese_title", "year", "tmdb_id", "tmdb_title", "tmdb_original_title", "tmdb_year", "tmdb_imdb_id")
def _moviepilot_success(response: Any) -> bool:
    if not isinstance(response, dict):
        return False
    val = response.get("success")
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val == 1
    return str(val or "").strip().casefold() in {"true", "1", "yes", "ok", "success"}
def _candidate_site(torrent: dict[str, Any], site_name: str, sites: list[dict[str, Any]]) -> dict[str, Any] | None:
    sid = to_int(torrent.get("_site_id") or 0)
    return next((s for s in sites if sid and to_int(s["id"]) == sid), None) or next((s for s in sites if str(s["name"]) == site_name), None)
def _submission_torrent(torrent: dict[str, Any], site: dict[str, Any] | None, *, hit_and_run: bool = False) -> dict[str, Any]:
    payload = dict(torrent)
    payload["hit_and_run"] = bool(payload.get("hit_and_run") or hit_and_run)
    if site and str(site.get("adapter")) in COOKIE_ADAPTERS:
        payload["site_cookie"] = str(site.get("cookie") or "")
        payload["site_ua"] = str(site.get("user_agent") or payload.get("site_ua") or "")
    return payload
def _is_timeout(exc: BaseException) -> bool:
    return isinstance(exc, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException))
async def _confirm_added_in_transmission(film: dict[str, Any], candidate: Any, known_hashes: set[str], submit_started: float) -> str | None:
    cname = normalized_download_name(candidate["title"])
    for attempt in range(CONFIRM_ATTEMPTS):
        if attempt:
            await asyncio.sleep(CONFIRM_WAIT_SECONDS)
        try:
            torrents = await fetch_downloads_now()
        except Exception:
            continue
        for t in torrents:
            th = str(t.get("hashString") or "").casefold()
            if not th or th in known_hashes or to_int(t.get("addedDate")) < submit_started - 60:
                continue
            name = str(first_value(t, ("name", "torrent_name"), ""))
            if (cname and normalized_download_name(name) == cname) or torrent_matches_item(film, name):
                return th
    return None
def _matches_active_torrent(candidate: Any, item: dict[str, Any], active_torrents: list[dict[str, Any]]) -> bool:
    cname = normalized_download_name(candidate["title"])
    for t in active_torrents:
        raw_name = str(first_value(t, ("name", "torrent_name"), ""))
        if (cname and normalized_download_name(raw_name) == cname) or torrent_matches_item(item, raw_name):
            return True
    return False
def _playlist_item_from_candidate(c: Any, *, prefix: str = "playlist_") -> dict[str, Any]:
    return {"id": c["playlist_snapshot_id"] if prefix else c["playlist_item_id"], **{f: c[f"{prefix}{f}"] for f in _PLAYLIST_FIELDS}}
@router.post("/api/selection/items/{candidate_id}", response_model=SelectionToggled)
async def toggle_selection(candidate_id: str, force: bool = False) -> dict[str, Any]:
    prune_raw_candidates()
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cand = queries.selection_candidate(conn, candidate_id)
        if not cand:
            raise HTTPException(404, "候选不存在")
        if queries.is_selected(conn, candidate_id):
            queries.remove_from_selection(conn, candidate_id)
            return {"candidate_id": candidate_id, "in_selection": False}
        if cand["eligibility"] != "eligible":
            reason = str(cand["exclusion_reason"] or "不符合允许组合")
            if not (force and exclusion_overridable(reason)):
                suffix = "（可在“等待资源”里人工放行）" if exclusion_overridable(reason) else "，不能放行"
                raise HTTPException(422, f"该资源已被电影策略排除：{reason}{suffix}")
            if candidate_id not in raw_candidates:
                raise HTTPException(409, "该候选的搜索上下文已失效，请重新寻片后再放行")
            queries.override_exclusion(conn, candidate_id, f"人工放行：{short_exclusion_reason(reason)}")
            event_logger().info("selection_manual_override", extra={"detail": f"人工放行了一条不符合入馆标准的资源：{reason}"})
        if candidate_id not in raw_candidates:
            raise HTTPException(409, "该候选的搜索上下文已失效，请重新寻片后再加入待入馆清单")
        if queries.same_release_selected(conn, cand["playlist_item_id"], cand["site_name"], cand["resource_key"]):
            raise HTTPException(422, "该发布已在待入馆清单中（相同影片与站点），请先移除现有条目")
        queries.add_to_selection(conn, candidate_id)
        return {"candidate_id": candidate_id, "in_selection": True}
@router.get("/api/selection", response_model=list[SelectionItem])
async def selection() -> list[dict[str, Any]]:
    prune_raw_candidates()
    with connect() as conn:
        items = queries.selection_items(conn)
    try:
        torrents, _ = await _current_downloads_cached()
    except Exception:
        torrents = []
    active = [t for t in torrents if is_transmission_downloading(t) and not long_stalled(t)]
    for item in items:
        raw_meta = item.pop("metadata_json", None)
        item["hit_and_run"] = is_hit_and_run_meta(_decode_meta_json(raw_meta)) if raw_meta else False
        item["detail_url"] = safe_detail_url(item.get("detail_url"))
        item["context_available"] = item["id"] in raw_candidates
        item["downloading"] = bool(active) and item["library_state"] != "in_library" and _matches_active_torrent(item, _playlist_item_from_candidate(item, prefix=""), active)
    return items
def _cancel_prechecks(prechecks: dict[str, tuple[Any, Any]]) -> None:
    for pair in prechecks.values():
        for task in pair:
            if task is not None and not task.done():
                task.cancel()
def _drop_from_selection(candidate_id: str) -> None:
    with connect() as conn:
        queries.remove_from_selection(conn, candidate_id)
async def _check_emby(emby: EmbyClient, c: Any) -> str:
    try:
        st, _, _ = await library_details(
            emby, str(c["playlist_tmdb_title"] or c["playlist_chinese_title"] or c["playlist_original_title"]),
            c["playlist_tmdb_year"] or c["playlist_year"], c["playlist_tmdb_id"], c["playlist_tmdb_imdb_id"] or c["playlist_imdb_id"],
        )
        return st
    except Exception:
        return "unknown"
async def _check_site(c: Any, raw: dict[str, Any], site: dict[str, Any] | None) -> tuple[bool | None, dict[str, Any], str | None]:
    if not site or str(site.get("adapter")) != "nexusphp":
        return True, raw, None
    try:
        await wait_for_site_rate_limit(site)
        detail_url, enclosure = c["detail_url"] or (raw.get("torrent") or {}).get("detail_url"), (raw.get("torrent") or {}).get("enclosure")
        present, fresh_link = await with_cookie_refresh(site, lambda cur: verify_and_refresh(cur, detail_url, enclosure))
        if present and is_signed_download(enclosure):
            if not fresh_link:
                raise RuntimeError("下载地址已过期，详情页上没有找到新的下载地址")
            raw = {**raw, "torrent": {**raw["torrent"], "enclosure": fresh_link}}
        return present, raw, None
    except Exception as exc:
        return None, raw, f"无法确认种子仍在{site['name']}：{safe_error(exc, 200)}"
@router.get("/api/selection/submit-status", response_model=SubmitStatus)
async def submit_status() -> dict[str, Any]:
    return {"running": selection_submit_lock.locked()}
@router.post("/api/selection/submit", response_model=SubmitResult)
async def submit_selection() -> dict[str, Any]:
    prune_raw_candidates()
    if selection_submit_lock.locked():
        raise HTTPException(409, "待入馆清单正在提交，请勿重复操作")
    async with selection_submit_lock:
        with connect() as conn:
            rows = queries.selection_for_submission(conn)
            sites = all_sites(conn)
        if not rows:
            raise HTTPException(422, "待入馆清单为空")
        emby, gate, prechecks = EmbyClient(), asyncio.Semaphore(4), {}
        async def limited(fn: Any, *args: Any) -> Any:
            async with gate:
                return await fn(*args)
        for cand in rows:
            if raw_early := raw_candidates.get(cand["id"]):
                site_early = _candidate_site(raw_early.get("torrent") or {}, str(cand["site_name"] or ""), sites)
                prechecks[cand["id"]] = (
                    asyncio.ensure_future(limited(_check_emby, emby, cand)),
                    asyncio.ensure_future(limited(_check_site, cand, raw_early, site_early)) if site_early else None,
                )
        try:
            current_torrents = await downloads_for_submit()
        except Exception as exc:
            _cancel_prechecks(prechecks)
            raise HTTPException(503, "无法确认 Transmission 当前下载任务（可能正忙），已暂停提交，请稍后再试") from exc
        known_hashes = {str(t.get("hashString") or "").casefold() for t in current_torrents}
        submit_started = time.time()
        active_torrents = [t for t in current_torrents if is_transmission_downloading(t) and not long_stalled(t)]
        moviepilot, completed, needs_research, submitted_tasks, expired_items = MoviePilotClient(), 0, 0, [], []
        try:
            downloader = await moviepilot.transmission_downloader()
        except Exception as exc:
            _cancel_prechecks(prechecks)
            raise HTTPException(503, f"无法确认 MoviePilot 的 Transmission 下载器，已暂停提交：{safe_error(exc, 200)}") from exc
        try:
            skipped, blocked_unknown, removed, blocked_site, submitted_items_in_batch = [], [], [], [], set()
            for cand in rows:
                playlist_item = _playlist_item_from_candidate(cand)
                item_snapshot = playlist_item_snapshot({**playlist_item, "library_state": cand["playlist_library_state"], "library_checked_at": cand["playlist_library_checked_at"]})
                raw = raw_candidates.get(cand["id"])
                if raw and raw.get("tmdb_id") and cand["playlist_tmdb_id"] and to_int(raw["tmdb_id"]) != to_int(cand["playlist_tmdb_id"]):
                    raw = None
                resource_key = cand["resource_key"] or resource_fingerprint(cand["title"], cand["size"])
                if not raw:
                    needs_research += 1
                    expired_items.append({"candidate_id": cand["id"], "title": cand["playlist_original_title"]})
                    msg = "搜索上下文已失效，请重新寻片后加入待入馆清单"
                    with connect() as conn:
                        if not queries.failure_recorded(conn, cand["id"], msg):
                            queries.record_submission(conn, cand, snapshot_json=json_value(item_snapshot), resource_key=resource_key, success=False, message=msg)
                    continue
                with connect() as conn:
                    already = queries.release_already_submitted(conn, cand["id"], resource_key, cand["playlist_item_id"], cand["site_name"])
                if already or to_int(cand["playlist_item_id"]) in submitted_items_in_batch:
                    skipped.append({"candidate_id": cand["id"], "title": cand["playlist_original_title"], "reason": "该发布已提交过"})
                    _drop_from_selection(cand["id"])
                    continue
                if _matches_active_torrent(cand, playlist_item, active_torrents):
                    skipped.append({"candidate_id": cand["id"], "title": cand["playlist_original_title"], "reason": "Transmission 正在下载"})
                    _drop_from_selection(cand["id"])
                    continue
                lib_state = await prechecks[cand["id"]][0]
                if lib_state == "in_library" and (cand["task_upgrade_above"] is None or not settings.upgrade_enabled):
                    skipped.append({"candidate_id": cand["id"], "title": cand["playlist_original_title"], "reason": "影片已入库"})
                    _drop_from_selection(cand["id"])
                    continue
                if lib_state == "unknown":
                    blocked_unknown.append({"candidate_id": cand["id"], "title": cand["playlist_original_title"], "reason": "无法确认 Emby 媒体库状态"})
                    continue
                site = _candidate_site(raw.get("torrent") or {}, str(cand["site_name"] or ""), sites)
                if (site_check := prechecks[cand["id"]][1]) is not None:
                    present, raw, blocked_reason = await site_check
                    if blocked_reason:
                        blocked_site.append({"candidate_id": cand["id"], "title": cand["playlist_original_title"], "reason": blocked_reason})
                        continue
                    if present is False:
                        with connect() as conn:
                            queries.exclude_deleted_on_site(conn, cand["id"], SITE_DELETED_REASON)
                        forget_raw_candidate(cand["id"])
                        removed.append({"candidate_id": cand["id"], "title": cand["playlist_original_title"], "reason": SITE_DELETED_REASON})
                        continue
                raw_meta = cand["metadata_json"] if "metadata_json" in cand.keys() else ""
                is_hr = bool((raw.get("torrent") or {}).get("hit_and_run")) or (is_hit_and_run_meta(_decode_meta_json(raw_meta)) if raw_meta else False)
                try:
                    if not raw.get("media"):
                        raise RuntimeError("缺少媒体信息，无法应用 MoviePilot 分类规则")
                    media = {
                        **raw["media"], "tmdb_id": cand["playlist_tmdb_id"] or raw["media"].get("tmdb_id"),
                        "tmdb_title": cand["playlist_tmdb_title"], "tmdb_original_title": cand["playlist_tmdb_original_title"], "tmdb_year": cand["playlist_tmdb_year"],
                    }
                    response = await moviepilot.download(media, _submission_torrent(raw["torrent"], site, hit_and_run=is_hr), downloader=downloader)
                    success = _moviepilot_success(response)
                    if not isinstance(response, dict):
                        message, submission_hash = "MoviePilot 返回格式无效，未确认提交成功", None
                    elif success:
                        message = response.get("message") or response.get("hash")
                        data = response.get("data") if isinstance(response.get("data"), dict) else {}
                        submission_hash = str(response.get("hash") or data.get("download_id") or "").strip() or None
                        submitted_tasks.append({"candidate_id": cand["id"], "hash": submission_hash, "mode": "moviepilot"})
                    else:
                        message, submission_hash = response.get("message") or "MoviePilot 未确认提交成功", None
                    message = sanitize_sensitive_text(message) if message else None
                except Exception as exc:
                    success, message, submission_hash = False, safe_error(exc), None
                    if _is_timeout(exc):
                        message = "MoviePilot 响应超时（Transmission 可能正忙）"
                        if found := await _confirm_added_in_transmission(playlist_item, cand, known_hashes, submit_started):
                            success, submission_hash, message = True, found, "MoviePilot 响应超时，已在 Transmission 里确认任务已添加"
                            known_hashes.add(found)
                            submitted_tasks.append({"candidate_id": cand["id"], "hash": submission_hash, "mode": "moviepilot"})
                if success and is_hr and submission_hash:
                    try:
                        tagged = await moviepilot.tag_torrent(submission_hash, ["HR"], downloader=downloader)
                    except Exception as exc:
                        tagged = False
                        event_logger().warning("moviepilot_hr_tag_failed", extra={"hash": submission_hash[:8], "error": safe_error(exc)})
                    else:
                        if not tagged:
                            event_logger().warning("moviepilot_hr_tag_failed", extra={"hash": submission_hash[:8], "error": "MoviePilot 未确认写入 HR 标签"})
                with connect() as conn:
                    queries.record_submission(conn, cand, snapshot_json=json_value(item_snapshot), resource_key=resource_key, success=success, message=message, submission_hash=submission_hash, hit_and_run=is_hr)
                    if success:
                        queries.mark_submitted(conn, cand["id"])
                        completed += 1
                    submitted_items_in_batch.add(to_int(cand["playlist_item_id"]))
                if success:
                    forget_raw_candidate(cand["id"])
        finally:
            _cancel_prechecks(prechecks)
        if needs_research and completed == 0 and not (skipped or removed or blocked_site):
            raise HTTPException(409, f"待入馆清单中 {needs_research} 个资源的搜索上下文已失效，请重新寻片后加入")
        failed = len(rows) - completed - len(skipped) - needs_research - len(blocked_unknown) - len(removed) - len(blocked_site)
        event_logger().info("download_submit", extra={
            "submitted": completed, "skipped": len(skipped), "blocked_unknown": len(blocked_unknown), "needs_research": needs_research, "failed": failed,
            "removed": len(removed), "blocked_site": len(blocked_site), "skipped_reasons": sorted({str(i.get("reason")) for i in skipped}),
        })
        if held := [*blocked_unknown, *blocked_site]:
            event_logger().warning("download_submit_blocked", extra={"detail": "；".join(f"{i['title']}：{i['reason']}" for i in held[:8]), "count": len(held)})
        return {
            "submitted": completed, "needs_research": needs_research, "expired_items": expired_items, "skipped": skipped,
            "blocked_unknown": blocked_unknown, "removed": removed, "blocked_site": blocked_site, "mode": "moviepilot", "tasks": submitted_tasks,
        }
