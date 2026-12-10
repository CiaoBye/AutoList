"""海报与剧照代理：fanart.tv → Emby → TMDB，不向浏览器暴露任何 API Key。"""
from __future__ import annotations
import re
from typing import Any, Awaitable, Callable
import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from ..clients import FANART_POSTER_URL, FanartClient, TMDBClient
from ..config import settings
from ..database import connect
from ..logs import event_logger
from ..queries.downloads import torrent_poster_path
from ..queries.films import film_artwork, remember_artwork, remember_overview
from ..security import safe_error
from ..services.films import fanart_version
from ..services.recognition import TMDB_POSTER_PATH, tmdb_overview
from ..state import fetch_once, poster_cache, remember_poster
from ..util import raster_image_media_type, to_int
router = APIRouter()
FALLBACK_POSTER_CACHE = "private, max-age=3600"
LONG_POSTER_CACHE = "private, max-age=604800"
def _img_response(image: tuple[bytes, str], cache: str = LONG_POSTER_CACHE) -> Response:
    return Response(content=image[0], media_type=image[1], headers={"Cache-Control": cache, "X-Content-Type-Options": "nosniff"})
def _require_recognized(item_id: int) -> dict[str, Any]:
    with connect() as conn:
        row = film_artwork(conn, item_id)
    if not row or not row["tmdb_id"]:
        raise HTTPException(404, "影片尚未识别")
    return row
def _remember(item_id: int, tmdb_id: int, col: str, val: str) -> None:
    with connect() as conn:
        remember_artwork(conn, item_id, tmdb_id, col, val)
def _remember_overview_from_details(item_id: int, tmdb_id: int, details: dict[str, Any]) -> None:
    with connect() as conn:
        remember_overview(conn, item_id, tmdb_id, tmdb_overview(details) or "", only_if_missing=True)
async def _fetch_cached_image(
    cache_key: str, fetcher: Callable[[], Awaitable[tuple[bytes, Any]]], *,
    fail_label: str, invalid_label: str, swallow_event: str | None = None, item_id: int = 0, dedupe: bool = True,
) -> tuple[bytes, str] | None:
    cached = poster_cache.get(cache_key)
    if cached is not None:
        return cached
    try:
        content, _ = await (fetch_once(cache_key, fetcher) if dedupe else fetcher())
    except httpx.HTTPStatusError as exc:
        if swallow_event:
            event_logger().warning(swallow_event, extra={"detail": f"#{item_id} {safe_error(exc)}"})
            return None
        raise HTTPException(404 if exc.response.status_code == 404 else 502, fail_label) from exc
    except Exception as exc:
        if swallow_event:
            event_logger().warning(swallow_event, extra={"detail": f"#{item_id} {safe_error(exc)}"})
            return None
        raise HTTPException(502, f"{fail_label}：{safe_error(exc)}") from exc
    media_type = raster_image_media_type(content) or ""
    if not media_type:
        if swallow_event:
            return None
        raise HTTPException(422, invalid_label)
    image = (content, media_type)
    remember_poster(cache_key, image)
    return image
async def _tmdb_poster_response(poster_path: str | None) -> Response:
    if not poster_path or not TMDB_POSTER_PATH.fullmatch(poster_path):
        raise HTTPException(404, "TMDB 没有这部影片的海报")
    img = await _fetch_cached_image(
        f"tmdb:{poster_path}", lambda: TMDBClient().poster_image(poster_path),
        fail_label="TMDB 海报读取失败", invalid_label="TMDB 返回的海报格式无效",
    )
    assert img is not None
    return _img_response(img)
@router.get("/api/playlist-items/{item_id}/tmdb-poster")
async def playlist_item_tmdb_poster(item_id: int) -> Response:
    row = _require_recognized(item_id)
    poster_path = row["tmdb_poster_path"]
    if poster_path is None:
        if not settings.tmdb_api_key:
            raise HTTPException(404, "未配置 TMDB，无法读取海报")
        try:
            details = await TMDBClient().movie_details(to_int(row["tmdb_id"]))
        except Exception as exc:
            raise HTTPException(502, f"TMDB 海报信息读取失败：{safe_error(exc)}") from exc
        cand = str(details.get("poster_path") or "")
        poster_path = cand if TMDB_POSTER_PATH.fullmatch(cand) else ""
        _remember(item_id, to_int(row["tmdb_id"]), "tmdb_poster_path", poster_path)
        _remember_overview_from_details(item_id, to_int(row["tmdb_id"]), details)
    return await _tmdb_poster_response(poster_path)
@router.get("/api/downloads/{torrent_hash}/poster")
async def download_poster(torrent_hash: str) -> Response:
    if not re.fullmatch(r"[0-9a-f]{40}", torrent_hash):
        raise HTTPException(404, "种子不存在")
    with connect() as conn:
        poster_path = torrent_poster_path(conn, torrent_hash)
    return await _tmdb_poster_response(poster_path)
async def _backfill_original_language(item_id: int, tmdb_id: int) -> str | None:
    if not settings.tmdb_api_key:
        return None
    from ..services.recognition import tmdb_original_language
    language = tmdb_original_language(await TMDBClient().movie_details(tmdb_id))
    if language:
        _remember(item_id, tmdb_id, "tmdb_original_language", language)
    return language
@router.get("/api/playlist-items/{item_id}/backdrop")
async def playlist_item_backdrop(item_id: int, v: str = "") -> Response:
    row = _require_recognized(item_id)
    tmdb_id = to_int(row["tmdb_id"])
    fanart_url, tmdb_path = row["fanart_backdrop_url"], row["tmdb_backdrop_path"]
    if fanart_url is None and settings.fanart_api_key:
        try:
            fanart_url = await FanartClient().movie_background_url(tmdb_id)
        except Exception as exc:
            event_logger().warning("fanart_backdrop_lookup_failed", extra={"detail": f"#{item_id} {safe_error(exc)}"})
        else:
            _remember(item_id, tmdb_id, "fanart_backdrop_url", fanart_url)
    image, chosen = None, ""
    if fanart_url and FANART_POSTER_URL.fullmatch(fanart_url):
        chosen = fanart_url
        image = await _fetch_cached_image(
            f"fanart-bg:{fanart_url}", lambda: FanartClient().background_image(fanart_url),
            fail_label="", invalid_label="", swallow_event="fanart_backdrop_fetch_failed", item_id=item_id, dedupe=False,
        )
    if image is None and settings.tmdb_api_key:
        if tmdb_path is None:
            try:
                details = await TMDBClient().movie_details(tmdb_id)
            except Exception as exc:
                raise HTTPException(502, f"TMDB 剧照信息读取失败：{safe_error(exc)}") from exc
            cand = str(details.get("backdrop_path") or "")
            tmdb_path = cand if TMDB_POSTER_PATH.fullmatch(cand) else ""
            _remember(item_id, tmdb_id, "tmdb_backdrop_path", tmdb_path)
            _remember_overview_from_details(item_id, tmdb_id, details)
        if tmdb_path and TMDB_POSTER_PATH.fullmatch(tmdb_path):
            chosen = chosen or tmdb_path
            image = await _fetch_cached_image(
                f"tmdb-bg:{tmdb_path}", lambda: TMDBClient().poster_image(tmdb_path, size="w1280"),
                fail_label="TMDB 剧照读取失败", invalid_label="TMDB 返回的剧照格式无效", dedupe=False,
            )
    if image is None:
        raise HTTPException(404, "没有可用的剧照")
    return _img_response(image, LONG_POSTER_CACHE if v == fanart_version(chosen) else FALLBACK_POSTER_CACHE)
@router.get("/api/playlist-items/{item_id}/fanart-poster")
async def playlist_item_fanart_poster(item_id: int, v: str = "") -> Response:
    row = _require_recognized(item_id)
    tmdb_id = to_int(row["tmdb_id"])
    poster_url = row["fanart_poster_url"]
    if poster_url is None and settings.fanart_api_key:
        try:
            language = row["tmdb_original_language"] or await _backfill_original_language(item_id, tmdb_id)
            poster_url = await FanartClient().movie_poster_url(tmdb_id, language)
        except Exception as exc:
            event_logger().warning("fanart_poster_lookup_failed", extra={"detail": f"#{item_id} {safe_error(exc)}"})
            poster_url = None
        else:
            _remember(item_id, tmdb_id, "fanart_poster_url", poster_url)
    if poster_url and FANART_POSTER_URL.fullmatch(poster_url):
        cached = await _fetch_cached_image(
            f"fanart:{poster_url}", lambda: FanartClient().poster_image(poster_url),
            fail_label="", invalid_label="", swallow_event="fanart_poster_fetch_failed", item_id=item_id,
        )
        if cached is not None:
            return _img_response(cached, LONG_POSTER_CACHE if v == fanart_version(poster_url) else FALLBACK_POSTER_CACHE)
    from .playlists import playlist_item_poster
    if row["emby_item_id"]:
        try:
            response = await playlist_item_poster(item_id, str(row["emby_image_tag"] or ""))
            response.headers["Cache-Control"] = FALLBACK_POSTER_CACHE
            return response
        except HTTPException:
            pass
    if not settings.tmdb_api_key:
        raise HTTPException(404, "没有可用的海报")
    response = await playlist_item_tmdb_poster(item_id)
    response.headers["Cache-Control"] = FALLBACK_POSTER_CACHE
    return response
