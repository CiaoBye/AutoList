"""Search task orchestration, attempts, and follow-up task creation."""
from __future__ import annotations
import asyncio
import json
import re
import sqlite3
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
import httpx
from fastapi import HTTPException
from ..candidate_policy import normalized_policy
from ..clients import EmbyClient, MTeamClient, NexusPHPClient, RSSClient, TorznabClient, retire_search_clients
from ..config import settings
from ..database import config_values, connect, json_value
from ..domain.releases import ReleaseClusters
from ..domain.titles import candidate_identity, canonical_item_year, is_transmission_downloading, normalized_download_name, torrent_matches_item
from ..logs import event_logger
from ..outbound import safe_detail_url
from ..queries.sites import searchable_site_ids, slow_site_ids
from ..schemas import MAX_SEARCH_ITEMS
from ..security import safe_error, sanitize_sensitive_text
from ..sites import SiteError
from ..sites.errors import SearchCaptcha
from ..state import forget_raw_candidate, prune_raw_candidates, remember_raw_candidate
from ..tasks import SEARCH, update_task_row
from ..util import first_value, resource_fingerprint, rows_to_dicts, secret_free, to_int, utc_now
from .cookiecloud import with_cookie_refresh
from .library import library_details
from .recognition import analyze_candidate, ensure_alt_titles, persist_tmdb_item, recognize_item
from .site_limits import SITE_REQUEST_GAP_SECONDS, _site_request_times, wait_for_site_rate_limit  # noqa: F401
from .site_pause import maybe_auto_pause
from .transmission_snapshot import (  # noqa: F401
    _current_downloads_cached,
    downloads_for_submit,
    fetch_downloads_now,
    invalidate_downloads_snapshot,
)
WAIT_BACKOFF_DAYS = (3, 7, 14, 30, 60, 90)
SEARCH_FILM_CONCURRENCY = 3
SEARCH_SITE_CONCURRENCY = 1
SEARCH_REQUEST_CONCURRENCY = 10
SUPPLEMENT_MIN_RELEASES = 3
SLOW_SEARCH_MS = 6000
SITE_BLOCKED = "site_blocked"
SITE_CAPTCHA = "site_captcha"
LOCAL_BUSY = "local_busy"
CAPTCHA_PROBE_SECONDS = 60
CAPTCHA_WAIT_SECONDS = 20 * 60
BLOCKING_ERRORS = {SITE_BLOCKED, SITE_CAPTCHA}
TRANSIENT_RETRY_DELAYS = (3.0, 6.0)
SEARCH_ERROR_MESSAGES = {
    LOCAL_BUSY: "本机连接池忙，已自动重建连接池，请稍后重试",
    "dns_error": "无法解析站点地址，请检查域名或 DNS 设置",
    "connect_error": "无法连接站点，请检查地址和网络",
    "timeout": "站点响应超时，请稍后重试",
    "auth_error": "站点认证失败，请检查登录信息",
    "rate_limit": "站点请求过于频繁，请稍后重试",
    "http_error": "站点返回异常，请稍后重试或检查站点状态",
    "parse_error": "站点返回内容无法解析，请重试或检查站点适配",
    "error": "站点搜索失败，请查看日志后重试",
}
_site_request_slots: dict[int, tuple[asyncio.AbstractEventLoop, asyncio.Semaphore]] = {}
async def searchable_playlist_items(playlist_id: int, limit: int | None = None) -> dict[str, Any]:
    with connect() as conn:
        playlist = conn.execute("SELECT id,name FROM playlists WHERE id=?", (playlist_id,)).fetchone()
        if not playlist:
            raise HTTPException(404, "片单不存在")
        stats = conn.execute(
            "SELECT COUNT(*) AS total, SUM(CASE WHEN library_state='in_library' THEN 1 ELSE 0 END) AS in_library FROM playlist_items WHERE playlist_id=?",
            (playlist_id,),
        ).fetchone()
        rows = list(conn.execute("SELECT * FROM playlist_items WHERE playlist_id=? AND library_state!='in_library' ORDER BY rank_no", (playlist_id,)).fetchall())
        history_rows = conn.execute(
            "SELECT h.torrent_name,h.title,c.title AS candidate_title, COALESCE(h.playlist_item_id,c.playlist_item_id) AS playlist_item_id "
            "FROM download_history h LEFT JOIN candidates c ON c.id=h.candidate_id "
            "WHERE h.playlist_item_id IN (SELECT id FROM playlist_items WHERE playlist_id=?) "
            "OR c.playlist_item_id IN (SELECT id FROM playlist_items WHERE playlist_id=?)",
            (playlist_id, playlist_id),
        ).fetchall()
        candidate_rows = conn.execute(
            "SELECT NULL AS torrent_name,c.title,c.title AS candidate_title,c.playlist_item_id FROM candidates c "
            "JOIN playlist_items p ON p.id=c.playlist_item_id WHERE p.playlist_id=?",
            (playlist_id,),
        ).fetchall()
    torrents, tx_state = await _current_downloads_cached()
    base = {
        "playlist_id": playlist_id, "playlist_name": playlist["name"],
        "total_count": to_int(stats["total"] or 0), "in_library_count": to_int(stats["in_library"] or 0),
    }
    if tx_state == "unknown":
        return {**base, "downloading_count": None, "download_state": "unknown", "pending_count": 0, "items": []}
    downloading = [t for t in torrents if is_transmission_downloading(t)]
    download_names = {normalized_download_name(first_value(t, ("name", "torrent_name"), "")) for t in downloading}
    related_names = {
        norm: to_int(row["playlist_item_id"])
        for row in (*history_rows, *candidate_rows)
        for name in (row["torrent_name"], row["title"], row["candidate_title"])
        if (norm := normalized_download_name(name))
    }
    downloading_ids = {related_names[n] for n in download_names if n in related_names}
    for torrent in downloading:
        title = str(first_value(torrent, ("name", "torrent_name"), ""))
        for item in rows:
            iid = to_int(item["id"])
            if iid not in downloading_ids and torrent_matches_item(item, title):
                downloading_ids.add(iid)
    now_iso = datetime.now(timezone.utc).isoformat()
    queue = [i for i in rows if to_int(i["id"]) not in downloading_ids and not (i["next_search_at"] and str(i["next_search_at"]) > now_iso)]
    safe_limit = min(max(1, to_int(limit)), MAX_SEARCH_ITEMS) if limit is not None else MAX_SEARCH_ITEMS
    return {**base, "downloading_count": len(downloading), "download_state": tx_state, "pending_count": len(queue), "items": rows_to_dicts(queue[:safe_limit])}
def record_search_outcome(task_id: int, item_id: int, kept: int, had_site_failures: bool) -> None:
    with connect() as conn:
        row = conn.execute("SELECT wait_streak, wait_task_id FROM playlist_items WHERE id=?", (item_id,)).fetchone()
        if not row:
            return
        if kept > 0:
            conn.execute("UPDATE playlist_items SET wait_streak=0, next_search_at=NULL, wait_task_id=? WHERE id=?", (task_id, item_id))
            return
        if had_site_failures or to_int(row["wait_task_id"]) == task_id:
            return
        streak = to_int(row["wait_streak"]) + 1
        due = (datetime.now(timezone.utc) + timedelta(days=WAIT_BACKOFF_DAYS[min(streak, len(WAIT_BACKOFF_DAYS)) - 1])).isoformat()
        conn.execute("UPDATE playlist_items SET wait_streak=?, next_search_at=?, wait_task_id=? WHERE id=?", (streak, due, task_id, item_id))
def build_search_queries(item: sqlite3.Row, media: dict[str, Any]) -> list[tuple[str, str | None, str]]:
    keys = item.keys() if hasattr(item, "keys") else ()
    imdb_id = str(media.get("imdb_id") or (item["tmdb_imdb_id"] if "tmdb_imdb_id" in keys else None) or (item["imdb_id"] if "imdb_id" in keys else None) or "").strip() or None
    year = str((item["year"] if "year" in keys else None) or media.get("year") or canonical_item_year(item) or "").strip()
    titles = [str(v or "").strip() for v in (media.get("original_title"), media.get("title"), item["original_title"], item["chinese_title"])]
    queries: list[tuple[str, str | None, str]] = [(titles[0] or titles[1], imdb_id, f"IMDb {imdb_id}")] if imdb_id else []
    seen: set[str] = set()
    for title in titles:
        key = re.sub(r"\W+", "", title).casefold()
        if not title or key in seen:
            continue
        seen.add(key)
        kw = title if year and re.search(rf"(?:^|\D){re.escape(year)}(?:\D|$)", title) else f"{title} {year}".strip()
        queries.append((kw, None, kw))
    return queries[:4]
def update_task(task_id: int, **values: Any) -> None:
    update_task_row("search_tasks", {"status", "completed", "matched", "error_message", "done_item_ids_json"}, task_id, "无效的搜索任务字段", **values)
def task_log(task_id: int, level: str, stage: str, message: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO search_task_logs(task_id,level,stage,message,created_at) VALUES(?,?,?,?,?)",
            (task_id, level, stage, sanitize_sensitive_text(message, 1000), utc_now()),
        )
def begin_search_task_slot(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")
    active = to_int(conn.execute("SELECT COUNT(*) FROM search_tasks WHERE status IN ('queued','running')").fetchone()[0])
    if (err := SEARCH.capacity_error(active)) is not None:
        raise HTTPException(429, err)
def _site_request_slot(site_id: int) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    entry = _site_request_slots.get(site_id)
    if entry is None or entry[0] is not loop:
        entry = (loop, asyncio.Semaphore(SEARCH_SITE_CONCURRENCY))
        _site_request_slots[site_id] = entry
    return entry[1]
def classify_search_error(exc: Exception) -> tuple[str, str]:
    if isinstance(exc, SearchCaptcha):
        return SITE_CAPTCHA, str(exc)
    if isinstance(exc, SiteError):
        return SITE_BLOCKED, str(exc)
    if isinstance(exc, httpx.PoolTimeout):
        return LOCAL_BUSY, SEARCH_ERROR_MESSAGES[LOCAL_BUSY]
    tech = safe_error(exc).casefold()
    if isinstance(exc, httpx.TimeoutException) or "timed out" in tech or "timeout" in tech:
        return "timeout", SEARCH_ERROR_MESSAGES["timeout"]
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code in {401, 403}:
            return "auth_error", SEARCH_ERROR_MESSAGES["auth_error"]
        if code == 429:
            return "rate_limit", SEARCH_ERROR_MESSAGES["rate_limit"]
        return "http_error", f"站点返回 HTTP {code}，请稍后重试"
    if isinstance(exc, httpx.NetworkError) or re.search(r"(?:name or service not known|nodename nor servname|temporary failure in name resolution|gaierror)", tech):
        key = "dns_error" if re.search(r"(?:name or service not known|nodename nor servname|name resolution|gaierror)", tech) else "connect_error"
        return key, SEARCH_ERROR_MESSAGES[key]
    if isinstance(exc, (ValueError, TypeError, json.JSONDecodeError)) or re.search(r"(?:parse|xml|json)", tech):
        return "parse_error", SEARCH_ERROR_MESSAGES["parse_error"]
    return "error", SEARCH_ERROR_MESSAGES["error"]
def _set_site_status(site_id: Any, status: str, message: str) -> None:
    with connect() as conn:
        conn.execute("UPDATE pt_sites SET last_status=?,last_message=?,last_tested_at=? WHERE id=?", (status, message, utc_now(), site_id))
def mark_site_captcha(site: dict[str, Any], reason: str) -> None:
    _set_site_status(site["id"], "error", reason)
def mark_site_recovered(site: dict[str, Any]) -> None:
    _set_site_status(site["id"], "ok", "搜索恢复正常")
def clear_skipped_attempts(task_id: int, item_id: int, site_id: int) -> None:
    with connect() as conn:
        conn.execute(
            "DELETE FROM search_attempts WHERE task_id=? AND playlist_item_id=? AND site_id=? AND status='failed' AND error_code=?",
            (task_id, item_id, site_id, SITE_CAPTCHA),
        )
def record_search_attempt(
    task_id: int, item_id: int, site: dict[str, Any], attempt_no: int, status: str, result_count: int, duration_ms: int,
    error_code: str | None = None, error_message: str | None = None, query_count: int = 1,
) -> None:
    now = utc_now()
    with connect() as conn:
        conn.execute(
            "INSERT INTO search_attempts(task_id,playlist_item_id,site_id,site_name,attempt_no,status,result_count,duration_ms,error_code,error_message,query_count,created_at,finished_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, item_id, site["id"], site["name"], attempt_no, status, result_count, duration_ms, error_code,
             sanitize_sensitive_text(error_message, 500) if error_message else None, query_count, now, now),
        )
        if status == "failed" and error_code != LOCAL_BUSY and query_count > 0 and to_int(site.get("id")):
            maybe_auto_pause(conn, to_int(site["id"]), str(site["name"]))
def _is_pool_timeout(exc: Exception) -> bool:
    return isinstance(exc, httpx.PoolTimeout)
def _is_transient(exc: Exception) -> bool:
    return isinstance(exc, httpx.HTTPStatusError) and (exc.response.status_code >= 500 or exc.response.status_code == 429)
async def _search_with_retry(site: dict[str, Any], client: Any, title: str, imdb_id: str | None) -> list[dict[str, Any]]:
    for delay in (*TRANSIENT_RETRY_DELAYS, None):
        try:
            return await with_cookie_refresh(site, lambda current: client.search(current, title, imdb_id))
        except Exception as exc:
            if _is_pool_timeout(exc):
                retire_search_clients()
                if delay is not None:
                    continue
                raise
            if delay is None or not _is_transient(exc):
                raise
            await asyncio.sleep(delay)
            await wait_for_site_rate_limit(site)
    raise RuntimeError("unreachable")
@asynccontextmanager
async def _search_slot(site_slot: asyncio.Semaphore, shared_slot: asyncio.Semaphore) -> AsyncIterator[None]:
    async with site_slot:
        async with shared_slot:
            yield
async def search_one_site(
    task_id: int, item: sqlite3.Row, site: dict[str, Any], clients: dict[str, Any],
    semaphore: asyncio.Semaphore | AbstractAsyncContextManager[Any],
    queries: list[tuple[str, str | None, str]], *, is_target: Callable[[dict[str, Any]], bool] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], str | None, int, str | None]:
    req_sec = 0.0
    async with semaphore:
        q_count = 0
        try:
            client = clients.get(str(site["adapter"]))
            if client is None:
                raise RuntimeError(f"不支持的站点适配器：{site['adapter']}")
            unique: dict[str, dict[str, Any]] = {}
            errors: list[Exception] = []
            for title, imdb_id, _ in (queries[:1] if str(site["adapter"]) == "rss" else queries):
                await wait_for_site_rate_limit(site)
                q_count += 1
                started = time.monotonic()
                try:
                    rows = await _search_with_retry(site, client, title, imdb_id)
                except SiteError:
                    req_sec += time.monotonic() - started
                    raise
                except Exception as exc:
                    req_sec += time.monotonic() - started
                    errors.append(exc)
                    continue
                req_sec += time.monotonic() - started
                found_target = False
                for raw in rows:
                    torrent = dict(raw)
                    if imdb_id and is_target is not None and not found_target:
                        found_target = is_target(torrent)
                    torrent["_site_priority"], torrent["_site_id"] = to_int(site.get("priority") or 100), to_int(site["id"])
                    key = str(torrent.get("enclosure") or resource_fingerprint(str(first_value(torrent, ("title", "torrent_name", "name"), "")), first_value(torrent, ("size", "size_bytes"))))
                    unique[key] = torrent
                if found_target:
                    break
            torrents = list(unique.values())
            if not torrents and errors:
                raise errors[-1]
            record_search_attempt(task_id, to_int(item["id"]), site, 1, "success", len(torrents), max(0, to_int(req_sec * 1000)), query_count=q_count)
            return site, torrents, None, q_count, None
        except Exception as exc:
            code, reason = classify_search_error(exc)
            record_search_attempt(task_id, to_int(item["id"]), site, 1, "failed", 0, max(0, to_int(req_sec * 1000)), code, safe_error(exc), query_count=max(1, q_count))
            return site, [], reason, max(1, q_count), code
def resolution_height(value: Any) -> int | None:
    match = re.match(r"^(\d{3,4})p$", str(value or ""), re.I)
    return int(match.group(1)) if match else None
def apply_upgrade_floor(analysis: dict[str, Any], above: int | None) -> dict[str, Any]:
    if above is None or ((h := resolution_height(analysis.get("resolution"))) is not None and h > above):
        return analysis
    reason = f"不高于现有的 {above}p"
    return {**analysis, "eligible": False, "manual": True, "recommendation": "excluded", "reason": reason, "exclusion_reason": reason}
def _snapshot_ids(raw_value: Any, label: str) -> list[int] | None:
    if raw_value is None:
        return None
    try:
        values = json.loads(raw_value)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"任务保存的{label}快照无效") from exc
    if not isinstance(values, list) or any(isinstance(v, bool) or not str(v).isdigit() for v in values):
        raise RuntimeError(f"任务保存的{label}快照无效")
    return list(dict.fromkeys(to_int(v) for v in values))
async def run_search(task_id: int) -> None:
    prune_raw_candidates()
    emby, config = EmbyClient(), config_values()
    clients = {"torznab": TorznabClient(), "mteam": MTeamClient(), "nexusphp": NexusPHPClient(), "rss": RSSClient()}
    with connect() as conn:
        task = conn.execute("SELECT * FROM search_tasks WHERE id=?", (task_id,)).fetchone()
    if not task or task["status"] not in {"queued", "running"}:
        return
    upgrade_above: int | None = task["upgrade_above"]
    try:
        selected_items = _snapshot_ids(task["item_ids_json"], "影片")
        selected_sites = _snapshot_ids(task["site_ids_json"], "站点")
        raw_pairs = json.loads(task["pair_scope_json"] or "[]")
        if not isinstance(raw_pairs, list):
            raise ValueError
        pair_scope = {(to_int(p[0]), to_int(p[1])) for p in raw_pairs if isinstance(p, list) and len(p) == 2}
        with connect() as conn:
            if selected_items is None:
                items = list(conn.execute("SELECT * FROM playlist_items WHERE playlist_id=? AND rank_no BETWEEN ? AND ? ORDER BY rank_no", (task["playlist_id"], task["range_start"], task["range_end"])).fetchall())
            else:
                if not selected_items:
                    raise RuntimeError("任务快照中没有影片")
                items = list(conn.execute(f"SELECT * FROM playlist_items WHERE playlist_id=? AND id IN ({','.join('?' for _ in selected_items)}) ORDER BY rank_no", (task["playlist_id"], *selected_items)).fetchall())  # nosec B608
                if missing := set(selected_items) - {to_int(i["id"]) for i in items}:
                    raise RuntimeError(f"任务快照中的影片已不存在：{', '.join(str(v) for v in sorted(missing))}")
            if selected_sites is None:
                sites = rows_to_dicts(conn.execute("SELECT * FROM pt_sites WHERE enabled=1 AND search_enabled=1 ORDER BY priority,id").fetchall())
            else:
                if not selected_sites:
                    raise RuntimeError("任务快照中没有搜索站点")
                s_rows = conn.execute(f"SELECT * FROM pt_sites WHERE id IN ({','.join('?' for _ in selected_sites)}) ORDER BY priority,id", selected_sites).fetchall()  # nosec B608
                sites = rows_to_dicts(s_rows)
                if missing := set(selected_sites) - {to_int(s["id"]) for s in s_rows}:
                    raise RuntimeError(f"任务快照中的站点已不存在：{', '.join(str(v) for v in sorted(missing))}")
            if not items:
                raise RuntimeError("任务快照中没有可搜索影片")
            if not sites:
                raise RuntimeError("没有可用的搜索站点")
    except Exception as exc:
        reason = safe_error(exc)
        update_task(task_id, status="failed", error_message=reason)
        task_log(task_id, "error", "snapshot", f"搜索快照校验失败：{reason}")
        return
    update_task(task_id, status="running")
    task_log(task_id, "info", "task", f"开始搜索，共 {len(items)} 部影片、{len(sites)} 个搜索来源")
    matched, warnings, blocked_sites = 0, [], {}
    film_slots, request_slots = asyncio.Semaphore(SEARCH_FILM_CONCURRENCY), asyncio.Semaphore(SEARCH_REQUEST_CONCURRENCY)
    site_slots = {to_int(s["id"]): _site_request_slot(to_int(s["id"])) for s in sites}
    with connect() as conn:
        slow_ids = slow_site_ids(conn, SLOW_SEARCH_MS) if settings.search_slow_as_supplement else set()
    is_sup = lambda s: bool(to_int(s.get("supplement_only"))) or to_int(s["id"]) in slow_ids
    main_sites, supplement_sites = [s for s in sites if not is_sup(s)], [s for s in sites if is_sup(s)]
    if slow_names := [str(s["name"]) for s in sites if to_int(s["id"]) in slow_ids and not to_int(s.get("supplement_only"))]:
        task_log(task_id, "info", "search", "响应慢的站点只在其他站点候选不足时才搜索：" + "、".join(slow_names))
    try:
        policy = normalized_policy(json.loads(config.get("candidate_policy") or "{}"))
    except (TypeError, json.JSONDecodeError):
        policy = normalized_policy({})
    done_item_ids: list[int] = []
    kept_by_film: dict[int, int] = {}
    captcha_waiting: dict[int, list[tuple[dict[str, Any], list[tuple[str, str | None, str]]]]] = {}
    async def prepare_film(item: sqlite3.Row) -> dict[str, Any] | None:
        label = f"#{item['rank_no']} {item['original_title']}"
        task_log(task_id, "info", "recognize", f"开始识别 {label}")
        tmdb_media = await recognize_item(item)
        if not tmdb_media:
            raise RuntimeError("TMDB 未返回匹配结果")
        tmdb_id = to_int(tmdb_media["id"])
        media = {
            "source": "themoviedb", "tmdb_id": tmdb_id, "imdb_id": tmdb_media.get("imdb_id") or item["imdb_id"],
            "title": tmdb_media.get("title") or item["chinese_title"] or item["original_title"],
            "original_title": tmdb_media.get("original_title") or item["original_title"],
            "year": str(tmdb_media.get("release_date") or item["year"] or "")[:4] or None,
            "release_date": tmdb_media.get("release_date"), "type": "电影", "poster_path": tmdb_media.get("poster_path"),
        }
        persist_tmdb_item(to_int(item["id"]), tmdb_media, item["imdb_id"])
        with connect() as conn:
            item = conn.execute("SELECT * FROM playlist_items WHERE id=?", (item["id"],)).fetchone()
        if item is None:
            raise RuntimeError("搜索中的影片已不存在")
        item = await ensure_alt_titles(item)
        task_log(task_id, "info", "recognize", f"识别完成 {label} → TMDB {tmdb_id}")
        lib_state, emby_id, image_tag = await library_details(emby, str(media["title"]), to_int(media["year"]) if media.get("year") else item["year"], tmdb_id, media.get("imdb_id"))
        with connect() as conn:
            conn.execute("UPDATE playlist_items SET library_state=?,library_checked_at=?,emby_item_id=?,emby_image_tag=? WHERE id=?", (lib_state, utc_now(), emby_id, image_tag, item["id"]))
        task_log(task_id, "info", "library", f"Emby 状态：{lib_state}")
        if lib_state == "in_library" and upgrade_above is None:
            task_log(task_id, "info", "search", f"{label} 已有实体文件，跳过站点搜索")
            return None
        if lib_state == "in_library":
            task_log(task_id, "info", "search", f"{label} 升级搜索：只保留高于 {upgrade_above}p 的资源")
        queries = build_search_queries(item, media)
        task_log(task_id, "info", "search", "检索词：" + " → ".join(q[2] for q in queries))
        return {"item": item, "media": media, "tmdb_id": tmdb_id, "state": lib_state, "label": label, "queries": queries, "pairs": [], "site_failures": 0}
    async def search_sites(film: dict[str, Any], film_sites: list[dict[str, Any]], queries: list[tuple[str, str | None, str]]) -> None:
        item, media, label = film["item"], film["media"], film["label"]
        is_target = lambda t: candidate_identity(item, media, str(first_value(t, ("title", "torrent_name", "name"), "")), first_value(t, ("imdbid", "imdb_id")))[0]
        item_sites = [s for s in film_sites if not pair_scope or (to_int(item["id"]), to_int(s["id"])) in pair_scope]
        for s in item_sites:
            sid = to_int(s["id"])
            if sid in blocked_sites:
                film["site_failures"] += 1
                code, msg = blocked_sites[sid]
                record_search_attempt(task_id, to_int(item["id"]), s, 1, "failed", 0, 0, code, f"本次任务已跳过：{msg}", query_count=0)
                if code == SITE_CAPTCHA:
                    captcha_waiting.setdefault(sid, []).append((film, queries))
        results = await asyncio.gather(*(
            search_one_site(task_id, item, s, clients, _search_slot(site_slots[to_int(s["id"])], request_slots), queries, is_target=is_target)
            for s in item_sites if to_int(s["id"]) not in blocked_sites
        ))
        for site, torrents, reason, q_count, code in results:
            if reason:
                film["site_failures"] += 1
                sid = to_int(site["id"])
                if code in BLOCKING_ERRORS:
                    paused = code == SITE_CAPTCHA
                    note = "暂停该站点，其他站点搜完后等待恢复再补搜" if paused else "本次任务后续影片跳过该站点"
                    if sid not in blocked_sites:
                        warnings.append(f"{site['name']}：{reason}（{note}）")
                        if paused:
                            mark_site_captcha(site, reason)
                    blocked_sites[sid] = (code, reason)
                    if paused:
                        captcha_waiting.setdefault(sid, []).append((film, queries))
                    task_log(task_id, "warning", "search", f"{site['name']} 搜索失败：{reason}；{note}")
                else:
                    warnings.append(f"{label} · {site['name']}：{reason}")
                    task_log(task_id, "warning", "search", f"{site['name']} 搜索失败：{reason}")
                event_logger().warning("site_search_failed", extra={"task_id": task_id, "rank": item["rank_no"], "movie": item["original_title"], "site": site["name"], "error": reason[:300]})
                continue
            film["pairs"].extend((media, t) for t in torrents)
            task_log(task_id, "info", "search", f"{site['name']} 返回 {len(torrents)} 个资源（{q_count} 个检索词）")
    def save_candidates(film: dict[str, Any]) -> int:
        item, label, lib_state, tmdb_id, site_failures = film["item"], film["label"], film["state"], film["tmdb_id"], film["site_failures"]
        with connect() as conn:
            rows = conn.execute(
                "SELECT c.id, c.site_name, c.resource_key, s.candidate_id IS NOT NULL AS picked FROM candidates c "
                "LEFT JOIN selection_items s ON s.candidate_id=c.id WHERE c.task_id=? AND c.playlist_item_id=?",
                (task_id, item["id"]),
            ).fetchall()
            stale = [r["id"] for r in rows if not r["picked"]]
            picked_keys = {(r["site_name"], r["resource_key"]) for r in rows if r["picked"]}
        def eval_torrent(source_media: dict[str, Any] | None, torrent: dict[str, Any], index: int = 0) -> tuple[str, dict[str, Any]]:
            title = str(first_value(torrent, ("title", "torrent_name", "name"), "未知资源"))
            an = analyze_candidate(title, index, config, torrent, policy)
            ok, reason = candidate_identity(item, source_media, title, first_value(torrent, ("imdbid", "imdb_id")))
            if not ok:
                an = {**an, "eligible": False, "manual": True, "recommendation": "excluded", "reason": reason, "exclusion_reason": reason}
            return title, apply_upgrade_floor(an, upgrade_above)
        scored = [(pair, analyze_candidate(str(first_value(pair[1], ("title", "torrent_name", "name"), "")), 0, config, pair[1], policy)["ranking"]) for pair in film["pairs"]]
        pairs = [pair for pair, _ in sorted(scored, key=lambda x: x[1])]
        limit, eligible_keys, excluded_keys, selected_pairs, selected_keys, exclusion_counts, releases = to_int(policy["candidate_limit"]), [], [], [], set(), Counter(), ReleaseClusters()
        for pair in pairs:
            title, an = eval_torrent(film["media"], pair[1], 0)
            if not an["eligible"]:
                exclusion_counts[str(an.get("exclusion_reason") or "不符合允许组合")] += 1
            key = releases.key(title, first_value(pair[1], ("size", "size_bytes")), an.get("group"), an.get("resolution"))
            bucket = eligible_keys if an["eligible"] else excluded_keys
            if key not in bucket:
                if len(bucket) >= limit:
                    continue
                bucket.append(key)
            sel_key = ("eligible" if an["eligible"] else "excluded", key, str(first_value(pair[1], ("site_name", "site"), pair[1].get("_site_id") or "")))
            if sel_key not in selected_keys:
                selected_keys.add(sel_key)
                selected_pairs.append(pair)
        kept = len(eligible_keys)
        summary = {"rank": item["rank_no"], "movie": item["original_title"], "results": len(pairs), "kept": kept, "excluded": [{"reason": r, "count": c} for r, c in exclusion_counts.most_common(3)]}
        if site_failures:
            summary["site_failures"] = site_failures
        task_log(task_id, "info", "summary", json.dumps(summary, ensure_ascii=False))
        event_logger().info("movie_search_summary", extra={"task_id": task_id, "rank": item["rank_no"], "movie": item["original_title"], "results": len(pairs), "kept": kept, "excluded": len(excluded_keys)})
        candidate_rows: list[tuple[Any, ...]] = []
        raw_entries: list[tuple[str, dict[str, Any]]] = []
        for idx, (source_media, torrent) in enumerate(selected_pairs):
            cid = uuid.uuid4().hex
            title, an = eval_torrent(source_media, torrent, idx)
            meta = secret_free({
                "description": torrent.get("description"), "labels": torrent.get("labels", []), "volume_factor": torrent.get("volume_factor"),
                "promotion_until": torrent.get("promotion_until"), "publish_time": first_value(torrent, ("pubdate", "publish_time")),
                "hit_and_run": bool(torrent.get("hit_and_run")), "source": an["source"], "profile_label": an.get("profile_label"),
            })
            fp = resource_fingerprint(title, first_value(torrent, ("size", "size_bytes")))
            if (first_value(torrent, ("site_name", "site")), fp) in picked_keys:
                continue
            candidate_rows.append((
                cid, task_id, item["id"], idx, title, first_value(torrent, ("site_name", "site")), first_value(torrent, ("size", "size_bytes")),
                first_value(torrent, ("seeders", "seeder")), an["resolution"], an["codec"], an["group"], an["tier"], an["score"],
                json_value(an["breakdown"]), an["ranking"], an["recommendation"], an["reason"], fp, lib_state, to_int(an["manual"]),
                "eligible" if an["eligible"] else "excluded", an.get("exclusion_reason"), an.get("profile_id"),
                safe_detail_url(first_value(torrent, ("detail_url",))), json_value(meta), utc_now(),
            ))
            raw_entries.append((cid, {"media": source_media, "torrent": torrent, "tmdb_id": tmdb_id}))
        if stale or candidate_rows:
            with connect() as conn:
                if stale:
                    conn.executemany("DELETE FROM candidates WHERE id=?", [(cid,) for cid in stale])
                if candidate_rows:
                    conn.executemany(
                        "INSERT INTO candidates(id,task_id,playlist_item_id,candidate_index,title,site_name,size,seeders,resolution,codec,group_name,group_tier,score,score_breakdown,ranking,recommendation,recommendation_reason,resource_key,library_state,is_manual_only,eligibility,exclusion_reason,profile_id,detail_url,metadata_json,created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        candidate_rows,
                    )
        for cid, payload in raw_entries:
            remember_raw_candidate(cid, payload)
        for cid in stale:
            forget_raw_candidate(cid)
        task_log(task_id, "info", "candidate", f"{label} 保留 {kept} 个可下载候选，记录 {len(excluded_keys)} 个排除样本")
        if upgrade_above is None:
            record_search_outcome(task_id, to_int(item["id"]), kept, bool(site_failures))
        return kept
    def _update_kept(film: dict[str, Any]) -> None:
        nonlocal matched
        iid = to_int(film["item"]["id"])
        prev = kept_by_film.get(iid, 0)
        kept_by_film[iid] = save_candidates(film)
        matched += kept_by_film[iid] - prev
    def finish(item: sqlite3.Row) -> None:
        done_item_ids.append(to_int(item["id"]))
        update_task(task_id, completed=len(done_item_ids), matched=matched, done_item_ids_json=json_value(done_item_ids))
    async def process(item: sqlite3.Row) -> dict[str, Any] | None:
        film: dict[str, Any] | None = None
        async with film_slots:
            try:
                film = await prepare_film(item)
                if film is not None:
                    await search_sites(film, main_sites, film["queries"])
                    _update_kept(film)
            except Exception as exc:
                reason, label = safe_error(exc), f"#{item['rank_no']} {item['original_title']}"
                warnings.append(f"{label}：{reason}")
                task_log(task_id, "error", "movie", f"{label} 处理失败：{reason}")
                film = None
        if film is not None and supplement_sites and (pair_scope or kept_by_film[to_int(item["id"])] < SUPPLEMENT_MIN_RELEASES):
            return film
        finish(item)
        return None
    async def supplement(film: dict[str, Any]) -> None:
        async with film_slots:
            try:
                task_log(task_id, "info", "search", f"{film['label']} 可选资源不足 {SUPPLEMENT_MIN_RELEASES} 个，按 IMDb 补搜仅补缺站点")
                await search_sites(film, supplement_sites, film["queries"][:1])
                _update_kept(film)
            except Exception as exc:
                reason = safe_error(exc)
                warnings.append(f"{film['label']}：{reason}")
                task_log(task_id, "error", "movie", f"{film['label']} 补缺失败：{reason}")
        finish(film["item"])
    async def resume_captcha_site(site_id: int, waiting: list[tuple[dict[str, Any], list[tuple[str, str | None, str]]]]) -> None:
        site = next(s for s in sites if to_int(s["id"]) == site_id)
        minutes, deadline = CAPTCHA_WAIT_SECONDS // 60, time.monotonic() + CAPTCHA_WAIT_SECONDS
        task_log(task_id, "warning", "search", f"{site['name']} 需要搜索人机验证：{len(waiting)} 部影片等待该站点，每分钟试一次，最多等 {minutes} 分钟；可在浏览器打开该站种子列表页完成验证，恢复后自动继续")
        while True:
            await asyncio.sleep(CAPTCHA_PROBE_SECONDS)
            await wait_for_site_rate_limit(site)
            try:
                title, imdb_id, _ = waiting[0][1][0]
                await _search_with_retry(site, clients[str(site["adapter"])], title, imdb_id)
                break
            except SearchCaptcha:
                if time.monotonic() >= deadline:
                    task_log(task_id, "warning", "search", f"{site['name']} 等了 {minutes} 分钟仍需验证，这些影片留待“重试失败的站点”")
                    return
            except Exception as exc:
                task_log(task_id, "warning", "search", f"{site['name']} 恢复检查失败：{safe_error(exc)}，留待“重试失败的站点”")
                return
        task_log(task_id, "info", "search", f"{site['name']} 已恢复，继续为 {len(waiting)} 部影片搜索")
        blocked_sites.pop(site_id, None)
        mark_site_recovered(site)
        warnings[:] = [w for w in warnings if not w.startswith(f"{site['name']}：")]
        for film, queries in waiting:
            if site_id in blocked_sites:
                break
            clear_skipped_attempts(task_id, to_int(film["item"]["id"]), site_id)
            film["site_failures"] = max(0, film["site_failures"] - 1)
            await search_sites(film, [site], queries)
            _update_kept(film)
        update_task(task_id, matched=matched)
    try:
        if pending := [f for f in await asyncio.gather(*(process(i) for i in items)) if f is not None]:
            task_log(task_id, "info", "search", f"其他站点搜完，{len(pending)} 部影片补搜仅补缺站点")
            await asyncio.gather(*(supplement(f) for f in pending))
        if captcha_waiting:
            await asyncio.gather(*(resume_captcha_site(sid, w) for sid, w in list(captcha_waiting.items())))
        status = "partial" if warnings else "completed"
        update_task(task_id, status=status, completed=len(items), matched=matched, error_message="；".join(warnings[:5])[:500] if warnings else None)
        event_logger().info("search_task_finished", extra={"task_id": task_id, "status": status, "total": len(items), "completed": len(items), "matched": matched})
        task_log(task_id, "warning" if warnings else "info", "task", f"任务结束：{len(items)} 部已处理，{matched} 个候选，{len(warnings)} 个警告")
    except asyncio.CancelledError:
        update_task(task_id, status="cancelled")
        raise
    except Exception as exc:
        reason = safe_error(exc)
        update_task(task_id, status="failed", error_message=reason)
        task_log(task_id, "error", "task", f"任务异常停止：{reason}")
def create_followup_search_task(task_id: int, failed_only: bool) -> tuple[int, int]:
    with connect() as conn:
        source = conn.execute("SELECT * FROM search_tasks WHERE id=?", (task_id,)).fetchone()
        if not source:
            raise HTTPException(404, "搜索任务不存在")
        if source["status"] in {"queued", "running"}:
            raise HTTPException(409, "任务仍在执行，完成后才能重试或重新搜索")
        begin_search_task_slot(conn)
        source = conn.execute("SELECT * FROM search_tasks WHERE id=?", (task_id,)).fetchone()
        if not source:
            raise HTTPException(404, "搜索任务不存在")
        site_ids, item_ids, pair_scope, searchable = [], [], [], set(searchable_site_ids(conn))
        if failed_only:
            all_failed = conn.execute("SELECT DISTINCT site_id,playlist_item_id FROM search_attempts WHERE task_id=? AND status='failed' AND site_id IS NOT NULL", (task_id,)).fetchall()
            if not all_failed:
                raise HTTPException(422, "该任务没有可重试的站点失败记录")
            failed = [r for r in all_failed if to_int(r["site_id"]) in searchable]
            if not failed:
                raise HTTPException(422, "失败的站点都已不参与搜索，无需重试")
            site_ids = sorted({to_int(r["site_id"]) for r in failed})
            item_ids = sorted({to_int(r["playlist_item_id"]) for r in failed})
            pair_scope = sorted([[to_int(r["playlist_item_id"]), to_int(r["site_id"])] for r in failed])
        else:
            if not searchable:
                raise HTTPException(422, "没有参与搜索的站点，请先在馆务中开启")
            try:
                item_ids = [to_int(v) for v in json.loads(source["item_ids_json"] or "[]")]
                source_pairs = json.loads(source["pair_scope_json"] or "[]")
            except (TypeError, ValueError, json.JSONDecodeError):
                item_ids, source_pairs = [], []
            if source_pairs:
                pair_scope = [p for p in source_pairs if isinstance(p, list) and len(p) == 2 and to_int(p[1]) in searchable]
                if not pair_scope:
                    raise HTTPException(422, "这次重试涉及的站点都已不参与搜索")
                site_ids = sorted({to_int(p[1]) for p in pair_scope})
        total, now = len(item_ids) if item_ids else to_int(source["total"]), utc_now()
        new_id = conn.execute(
            "INSERT INTO search_tasks(playlist_id,range_start,range_end,status,total,parent_task_id,trigger,site_ids_json,item_ids_json,pair_scope_json,upgrade_above,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (source["playlist_id"], source["range_start"], source["range_end"], "queued", total, task_id, "retry" if failed_only else "restart",
             json_value(site_ids) if site_ids else None, json_value(item_ids) if item_ids else None, json_value(pair_scope) if pair_scope else None,
             source["upgrade_above"], now, now),
        ).lastrowid
    return to_int(new_id), total
