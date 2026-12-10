"""影片：列表、详情、单片寻片与识别修正（重新识别、手动指定 TMDB）。"""
from __future__ import annotations
import asyncio
from typing import Any
import httpx
from fastapi import APIRouter, HTTPException, Query
from ..clients import EmbyClient, TMDBClient
from ..config import settings
from ..database import connect
from ..domain.titles import canonical_item_title, canonical_item_year
from ..logs import event_logger
from ..queries.films import film_item, playlist_items, playlist_summaries, remember_artwork, remember_overview, search_summary
from ..queries.search import insert_search_task, item_in_active_search
from ..queries.sites import searchable_site_ids, site_display_rows
from ..responses import FilmCleared, FilmDetail, FilmPage, FilmSearchStarted, FilmsUpgradeStarted, TmdbMatch
from ..schemas import FilmsUpgradePayload, FilmTmdbPayload
from ..security import safe_error, sanitize_sensitive_text
from ..services.candidates import candidate_view, latest_candidate_rows
from ..services.films import (
    FILM_ISSUE_LABELS,
    FILM_STATUSES,
    QUALITY_TIERS,
    backdrop_url,
    clear_candidates,
    dismiss_submit_failure,
    matches_query,
    project_films,
    reidentify_item,
    status_counts,
    store_library_state,
)
from ..services.history import projected_download_history
from ..services.identity import identity_flag
from ..services.library import hydrate_recent_emby_posters, library_details, summarize_versions
from ..services.recognition import TMDB_POSTER_PATH, localize_media, recognize_item, tmdb_overview
from ..services.search import begin_search_task_slot, run_search
from ..state import fetch_once
from ..tasks import SEARCH
from ..util import to_int
router = APIRouter()
MAX_FILM_PAGE_SIZE = 200
def _valid_status_filter(status: str) -> str:
    if status == "all" or status in FILM_STATUSES or status in {"watch:watched", "watch:unwatched"}:
        return status
    if status.startswith("tier:") and status.split(":", 1)[1] in {*(str(t) for t in QUALITY_TIERS), "unknown"}:
        return status
    if status.startswith("issue:") and status.split(":", 1)[1] in FILM_ISSUE_LABELS:
        return status
    raise HTTPException(422, "不支持的状态筛选")
def _status_matches(film: dict[str, Any], status: str) -> bool:
    if status == "all":
        return True
    if status.startswith("issue:"):
        return status.split(":", 1)[1] in film["issues"]
    if status.startswith("watch:"):
        return film.get("watched") is (status == "watch:watched")
    if status.startswith("tier:"):
        tier = status.split(":", 1)[1]
        return film["status"] == "in_library" and (not film.get("library_tier") if tier == "unknown" else film.get("library_tier") == int(tier))
    return film["status"] == status
@router.get("/api/films", response_model=FilmPage)
async def films(playlist_id: int | None = None, status: str = "all", q: str = Query(default="", max_length=120), page: int = 1, page_size: int = 60) -> dict[str, Any]:
    status = _valid_status_filter(status)
    safe_size = max(1, min(to_int(page_size, 60), MAX_FILM_PAGE_SIZE))
    with connect() as conn:
        playlists = playlist_summaries(conn)
        if playlist_id is not None and not any(p["id"] == playlist_id for p in playlists):
            raise HTTPException(404, "片单不存在")
        items = playlist_items(conn, playlist_id)
    searched = [f for f in await project_films(items) if matches_query(f, q)]
    counts, filtered = status_counts(searched), [f for f in searched if _status_matches(f, status)]
    pages = max(1, (len(filtered) + safe_size - 1) // safe_size)
    safe_page = max(1, min(to_int(page, 1), pages))
    start = (safe_page - 1) * safe_size
    return {"items": filtered[start:start + safe_size], "total": len(filtered), "page": safe_page, "page_size": safe_size, "pages": pages, "counts": counts, "playlists": playlists}
async def _library_versions(item: dict[str, Any]) -> list[dict[str, Any]]:
    if not settings.emby_base_url or not settings.emby_api_key:
        return []
    try:
        return await EmbyClient().versions(item.get("tmdb_id"), item.get("tmdb_imdb_id") or item.get("imdb_id"))
    except Exception:
        return []
def _best_tier(versions: list[dict[str, Any]]) -> int | None:
    return max(tiers) if (tiers := [v["tier"] for v in versions if v.get("tier")]) else None
OVERVIEW_FETCH_TIMEOUT_SECONDS = 3.0
async def _film_overview(item: dict[str, Any]) -> str | None:
    cached = item.get("tmdb_overview")
    if cached is not None:
        return str(cached).strip() or None
    tmdb_id = to_int(item.get("tmdb_id"))
    if not tmdb_id or not settings.tmdb_api_key:
        return None
    try:
        details = await asyncio.wait_for(
            fetch_once(f"tmdb-detail:{tmdb_id}", lambda: TMDBClient().movie_details(tmdb_id)),
            timeout=OVERVIEW_FETCH_TIMEOUT_SECONDS,
        )
    except Exception:
        return None
    if not isinstance(details, dict):
        return None
    text = tmdb_overview(details) or ""
    cand_bg = str(details.get("backdrop_path") or "")
    bg_path = cand_bg if TMDB_POSTER_PATH.fullmatch(cand_bg) else None
    with connect() as conn:
        remember_overview(conn, to_int(item["id"]), tmdb_id, text)
        if item.get("tmdb_backdrop_path") is None and bg_path:
            remember_artwork(conn, to_int(item["id"]), tmdb_id, "tmdb_backdrop_path", bg_path)
            item["tmdb_backdrop_path"] = bg_path
    return text or None
@router.get("/api/films/{item_id}", response_model=FilmDetail)
async def film_detail(item_id: int) -> dict[str, Any]:
    with connect() as conn:
        if not (item := film_item(conn, item_id, with_playlist=True)):
            raise HTTPException(404, "影片不存在")
        cand_rows, site_rows = latest_candidate_rows(conn, [item_id]).get(item_id, []), site_display_rows(conn)
        search, search_sites, searching_now = search_summary(conn, item_id), len(searchable_site_ids(conn)), item_in_active_search(conn, item["playlist_id"], item_id)
    await hydrate_recent_emby_posters([item])
    overview = await _film_overview(item)
    history, film = await projected_download_history(limit=20, item_id=item_id), (await project_films([item]))[0]
    versions = await _library_versions(item) if film["library_state"] == "in_library" else []
    if versions:
        facts = summarize_versions(versions)
        if (facts["tier"], facts["size"], facts["copies"]) != (item.get("library_tier"), item.get("library_size"), item.get("library_copies")):
            with connect() as conn:
                conn.execute("UPDATE playlist_items SET library_tier=?,library_size=?,library_copies=? WHERE id=?", (facts["tier"], facts["size"], facts["copies"], item_id))
            film["library_tier"] = facts["tier"]
    for rec in history:
        rec["message"] = sanitize_sensitive_text(rec.get("message") or "", 300)
    return {
        **film, "backdrop_url": backdrop_url(item), "overview": overview, "playlist_name": item["playlist_name"], "library_checked_at": item.get("library_checked_at"),
        **candidate_view(cand_rows, site_rows), "next_search_at": item.get("next_search_at"),
        "identity_flag": identity_flag(item) if "no_eligible" in film["issues"] else None,
        "library_versions": versions if len(versions) > 1 else [], "library_tier": _best_tier(versions) or film.get("library_tier"),
        "upgrade_above": next((r["upgrade_above"] for r in cand_rows if r.get("upgrade_above") is not None), None),
        "upgrade_searching": film["library_state"] == "in_library" and searching_now, "upgrade_enabled": settings.upgrade_enabled,
        "history": history, "search": search, "search_site_count": search_sites,
    }
def _film_row(item_id: int) -> dict[str, Any]:
    with connect() as conn:
        if item := film_item(conn, item_id):
            return item
    raise HTTPException(404, "影片不存在")
def _require_upgrade_enabled() -> None:
    if not settings.upgrade_enabled:
        raise HTTPException(409, "升级画质功能已关闭（馆务 → 馆规里可以打开）")
def _require_tmdb() -> None:
    if not settings.tmdb_api_key:
        raise HTTPException(422, "请先在馆务中填写 TMDB API Key")
def _start_single_search(conn: Any, item: dict[str, Any], item_id: int, trigger: str, *, upgrade_above: int | None = None) -> int:
    if item_in_active_search(conn, item["playlist_id"], item_id):
        raise HTTPException(409, "这部影片正在寻片")
    begin_search_task_slot(conn)
    if not (site_ids := searchable_site_ids(conn)):
        raise HTTPException(422, "请先在馆务中选择至少一个参与搜索的站点")
    rank = to_int(item["rank_no"] or 0)
    return insert_search_task(conn, item["playlist_id"], range_start=rank, range_end=rank, trigger=trigger, site_ids=site_ids, item_ids=[item_id], upgrade_above=upgrade_above)
@router.post("/api/films/{item_id}/clear-candidates", response_model=FilmCleared)
async def clear_film_candidates(item_id: int) -> dict[str, Any]:
    with connect() as conn:
        if not (item := film_item(conn, item_id)):
            raise HTTPException(404, "影片不存在")
        if item_in_active_search(conn, item["playlist_id"], item_id):
            raise HTTPException(409, "这部影片正在寻片")
    return {"cleared": clear_candidates(item_id)}
@router.post("/api/films/{item_id}/dismiss-failure", response_model=FilmCleared)
async def dismiss_film_failure(item_id: int) -> dict[str, Any]:
    _film_row(item_id)
    dismiss_submit_failure(item_id)
    return {"cleared": 1}
@router.post("/api/films/{item_id}/search", response_model=FilmSearchStarted)
async def search_film(item_id: int) -> dict[str, Any]:
    with connect() as conn:
        if not (item := film_item(conn, item_id)):
            raise HTTPException(404, "影片不存在")
        if item["library_state"] == "in_library":
            raise HTTPException(409, "这部影片已经入馆")
        task_id = _start_single_search(conn, item, item_id, "film")
    SEARCH.start(task_id, run_search(task_id))
    return {"id": task_id, "status": "queued", "total": 1}
@router.post("/api/films/{item_id}/upgrade-search", response_model=FilmSearchStarted)
async def upgrade_search_film(item_id: int) -> dict[str, Any]:
    _require_upgrade_enabled()
    item = _film_row(item_id)
    if item["library_state"] != "in_library":
        raise HTTPException(409, "只有已入馆的影片才能升级")
    if not settings.emby_base_url or not settings.emby_api_key:
        raise HTTPException(422, "未配置 Emby，无法知道现有画质")
    tier = _best_tier(await _library_versions(item))
    if tier is None:
        raise HTTPException(409, "Emby 里没有读到这部影片的画质，无法判断是否需要升级")
    with connect() as conn:
        conn.execute("UPDATE playlist_items SET library_tier=? WHERE id=?", (tier, item_id))
    if tier >= 2160:
        raise HTTPException(409, "已经是 2160p，没有更高的画质可升级")
    with connect() as conn:
        task_id = _start_single_search(conn, item, item_id, "upgrade", upgrade_above=tier)
    event_logger().info("film_upgrade_search", extra={"movie": item["original_title"], "detail": f"升级搜索：现有最高 {tier}p"})
    SEARCH.start(task_id, run_search(task_id))
    return {"id": task_id, "status": "queued", "total": 1}
@router.post("/api/films/upgrade-search", response_model=FilmsUpgradeStarted)
async def upgrade_search_films(payload: FilmsUpgradePayload) -> dict[str, Any]:
    _require_upgrade_enabled()
    skipped, groups = [], {}
    with connect() as conn:
        for iid in dict.fromkeys(payload.ids):
            item = film_item(conn, iid)
            title = str(item.get("tmdb_title") or item.get("chinese_title") or item.get("original_title")) if item else str(iid)
            tier = to_int(item.get("library_tier") or 0) if item else 0
            reason = (
                "影片不存在" if not item else
                "还没有入馆" if item["library_state"] != "in_library" else
                "还不知道现有画质，先刷新 Emby 状态" if not tier else
                "已经是 2160p" if tier >= 2160 else
                "正在寻片" if item_in_active_search(conn, item["playlist_id"], iid) else None
            )
            if reason:
                skipped.append({"id": iid, "title": title, "reason": reason})
            else:
                groups.setdefault((to_int(item["playlist_id"]), tier), []).append(item)
    if not settings.emby_base_url or not settings.emby_api_key:
        raise HTTPException(422, "未配置 Emby，无法知道现有画质")
    task_ids, started = [], 0
    for (pid, tier), items in groups.items():
        try:
            with connect() as conn:
                begin_search_task_slot(conn)
                if not (site_ids := searchable_site_ids(conn)):
                    raise HTTPException(422, "请先在馆务中选择至少一个参与搜索的站点")
                ranks = [to_int(i["rank_no"] or 0) for i in items]
                task_id = insert_search_task(conn, pid, range_start=min(ranks), range_end=max(ranks), trigger="upgrade", site_ids=site_ids, item_ids=[to_int(i["id"]) for i in items], upgrade_above=tier)
        except HTTPException as exc:
            if not task_ids and exc.status_code != 429:
                raise
            skipped.extend({"id": to_int(i["id"]), "title": str(i["original_title"]), "reason": str(exc.detail)} for i in items)
            continue
        SEARCH.start(task_id, run_search(task_id))
        task_ids.append(task_id)
        started += len(items)
    event_logger().info("films_upgrade_search", extra={"detail": f"批量升级搜索 {started} 部"})
    return {"started": started, "task_ids": task_ids, "skipped": skipped}
async def _recheck_library(item_id: int) -> None:
    if not settings.emby_base_url or not settings.emby_api_key:
        return
    item = _film_row(item_id)
    st, eid, tag = await library_details(EmbyClient(), canonical_item_title(item), canonical_item_year(item), item.get("tmdb_id"), item.get("tmdb_imdb_id") or item.get("imdb_id"))
    store_library_state(item_id, st, eid, tag)
@router.post("/api/films/{item_id}/recognize", response_model=FilmDetail)
async def recognize_film(item_id: int) -> dict[str, Any]:
    item = _film_row(item_id)
    _require_tmdb()
    try:
        media = await recognize_item(item)
    except Exception as exc:
        raise HTTPException(502, f"TMDB 识别失败：{safe_error(exc)}") from exc
    if not media:
        raise HTTPException(422, "TMDB 没有找到可靠的匹配结果，可以在下方手动指定")
    reidentify_item(item_id, media, item.get("imdb_id"))
    await _recheck_library(item_id)
    event_logger().info("film_reidentified", extra={"movie": item["original_title"], "detail": f"重新识别为 TMDB {media.get('id')}（{media.get('title') or media.get('original_title')}）"})
    return await film_detail(item_id)
@router.get("/api/films/{item_id}/tmdb-matches", response_model=list[TmdbMatch])
async def tmdb_matches(item_id: int, q: str = Query(default="", max_length=120), year: int | None = None) -> list[dict[str, Any]]:
    item = _film_row(item_id)
    _require_tmdb()
    query, search_year = q.strip() or str(item["original_title"]), year if q.strip() else (year or item.get("year"))
    try:
        options = await TMDBClient().search_movie(query, search_year)
        if not options and search_year:
            options = await TMDBClient().search_movie(query, None)
    except Exception as exc:
        raise HTTPException(502, f"TMDB 搜索失败：{safe_error(exc)}") from exc
    return [
        {
            "tmdb_id": to_int(o.get("id")), "title": o.get("title") or o.get("original_title") or "", "original_title": o.get("original_title") or "",
            "year": to_int(rel[:4]) if (rel := str(o.get("release_date") or ""))[:4].isdigit() else None,
            "overview": str(o.get("overview") or "")[:140], "current": to_int(o.get("id")) == to_int(item.get("tmdb_id")),
        }
        for o in options[:10]
    ]
@router.post("/api/films/{item_id}/tmdb", response_model=FilmDetail)
async def set_film_tmdb(item_id: int, payload: FilmTmdbPayload) -> dict[str, Any]:
    item = _film_row(item_id)
    _require_tmdb()
    try:
        details = await TMDBClient().movie_details(payload.tmdb_id)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            raise HTTPException(404, "TMDB 上不存在这个影片编号") from exc
        raise HTTPException(502, f"TMDB 读取失败：{safe_error(exc)}") from exc
    except Exception as exc:
        raise HTTPException(502, f"TMDB 读取失败：{safe_error(exc)}") from exc
    if to_int(details.get("id")) != payload.tmdb_id:
        raise HTTPException(502, "TMDB 返回的影片编号不一致")
    details = await localize_media(details)
    reidentify_item(item_id, details, item.get("imdb_id"))
    await _recheck_library(item_id)
    event_logger().info("film_reidentified", extra={"movie": item["original_title"], "detail": f"手动指定为 TMDB {payload.tmdb_id}（{details.get('title') or details.get('original_title')}）"})
    return await film_detail(item_id)
