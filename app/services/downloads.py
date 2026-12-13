"""下载页：Transmission 里影视种子的状态，自动跳过纯音频等非视频种子，能对上提交记录的附上影片（只读，不操作 Transmission）。"""
from __future__ import annotations
import asyncio
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from ..clients import MoviePilotClient, TMDBClient, TransmissionClient
from ..config import settings
from ..database import connect
from ..domain.titles import TitleIndex, normalized_download_name
from ..logs import event_logger
from ..queries import downloads as queries
from ..security import safe_error, sanitize_sensitive_text, signed_media_url
from ..util import looks_like_series, media_kind, to_int, utc_now
from .films import poster_url
from .history import transfer_info
from .recognition import TMDB_POSTER_PATH
STATE_ORDER = {"downloading": 0, "checking": 1, "stalled": 2, "error": 3, "queued": 4, "paused": 5, "seeding": 6, "completed": 7}
STATES = tuple(STATE_ORDER)
SKIP_LABELS = {"moviepilot", "已整理", "hr"}
VIDEO_EXTENSIONS = frozenset({
    ".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".mts", ".iso", ".mov", ".wmv", ".flv",
    ".webm", ".m4v", ".mpg", ".mpeg", ".rmvb", ".rm", ".vob", ".ogm", ".divx", ".asf", ".3gp", ".bdmv", ".ifo",
})
_FALLBACK_FIELDS = ("id", "original_title", "chinese_title", "tmdb_title", "tmdb_original_title", "year", "tmdb_year", "tmdb_alt_titles_json")
HISTORY_PAGE_SIZE = 100
HISTORY_MAX_PAGES = 5
RECOGNIZE_PER_REQUEST = 6
UNKNOWN_RETRY = timedelta(days=7)
IDENTIFY_TIMEOUT_SECONDS = 8
HASH_PATTERN = re.compile(r"[0-9a-f]{40}")
ENRICH_PER_REQUEST = 6
ENRICH_RETRY_SECONDS = 3600.0
OVERVIEW_TIMEOUT_SECONDS = 30
OVERVIEW_STALE_SECONDS = 600
_title_index_cache: tuple[int, TitleIndex] | None = None
_fallback_cache: tuple[int, dict[str, int | None]] = (0, {})
_enrich_tried: dict[tuple[str, int], float] = {}
_last_overview: tuple[float, dict[str, Any]] | None = None
def torrent_state(torrent: dict[str, Any]) -> dict[str, Any]:
    info = transfer_info(torrent)
    try:
        finished = float(torrent.get("percentDone") or 0) >= 1
    except (TypeError, ValueError):
        finished = False
    if finished and info["state"] != "error":
        status = to_int(torrent.get("status"))
        st = "seeding" if status in (5, 6) else ("checking" if status in (1, 2) else "completed")
        info = {**info, "state": st, "eta_seconds": None, "percent": 100.0}
    return info
def _iso(epoch: Any) -> str | None:
    return datetime.fromtimestamp(v, tz=timezone.utc).isoformat() if (v := to_int(epoch)) > 0 else None
def _site(labels: Any) -> str | None:
    return next((t for raw in (labels or []) if (t := str(raw).strip()) and t.casefold() not in SKIP_LABELS), None)
def _film_index() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    with connect() as conn:
        rows = queries.submitted_films(conn)
    by_hash, by_name, films = {}, {}, {}
    for row in rows:
        item = dict(row)
        item["submitted_hit_and_run"] = bool(item.pop("submitted_hit_and_run", 0))
        if sh := str(item.pop("submission_hash") or "").strip().casefold():
            by_hash.setdefault(sh, item)
        if name := normalized_download_name(item.pop("torrent_name")):
            by_name.setdefault(name, item)
        films.setdefault(to_int(item["id"]), item)
    return by_hash, by_name, list(films.values())
def _direct_film(torrent: dict[str, Any], by_hash: dict[str, dict[str, Any]], by_name: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    return by_hash.get(str(torrent.get("hashString") or "").strip().casefold()) or by_name.get(normalized_download_name(torrent.get("name")))
def _films_signature(films: list[dict[str, Any]]) -> int:
    return hash(tuple(tuple(str(i.get(f) or "") for f in _FALLBACK_FIELDS) for i in films))
def _fallback_film(name: str, films: list[dict[str, Any]]) -> int | None:
    global _title_index_cache
    sig = _films_signature(films)
    if _title_index_cache is None or _title_index_cache[0] != sig:
        _title_index_cache = (sig, TitleIndex(films))
    found = _title_index_cache[1].match_strict(name)
    return to_int(found[0]["id"]) if len(found) == 1 else None
async def _match_films(
    torrents: list[dict[str, Any]], by_hash: dict[str, dict[str, Any]], by_name: dict[str, dict[str, Any]], films: list[dict[str, Any]],
) -> list[dict[str, Any] | None]:
    global _fallback_cache
    direct = [_direct_film(t, by_hash, by_name) for t in torrents]
    sig = _films_signature(films)
    cache = _fallback_cache[1] if _fallback_cache[0] == sig else {}
    names = {str(t.get("name") or "") for t, film in zip(torrents, direct) if film is None}
    if pending := sorted(n for n in names if n not in cache):
        cache = {**{n: cache[n] for n in names if n in cache}, **{n: _fallback_film(n, films) for n in pending}}
    _fallback_cache = (sig, cache)
    by_id = {to_int(i["id"]): i for i in films}
    return [film or by_id.get(cache.get(str(t.get("name") or "")) or 0) for t, film in zip(torrents, direct)]
def tmdb_poster_path(value: Any) -> str | None:
    text = str(value or "").strip()
    if "image.tmdb.org" in text:
        text = "/" + text.rstrip("/").rsplit("/", 1)[-1]
    return text if TMDB_POSTER_PATH.fullmatch(text) else None
def _history_tmdb_id(record: dict[str, Any]) -> int | None:
    if record.get("tmdbid"):
        return to_int(record["tmdbid"]) or None
    return (to_int(record.get("media_id")) or None) if str(record.get("media_source") or "").casefold() == "themoviedb" else None
def _year(value: Any) -> int | None:
    return int(m.group(0)) if (m := re.match(r"(19|20)\d{2}", str(value or ""))) else None
def _needs_lookup(cached: dict[str, Any] | None, now: datetime) -> bool:
    if cached is None:
        return True
    if cached["source"] != "none":
        return bool(cached.get("tmdb_id")) and not cached.get("media_type")
    try:
        return now - datetime.fromisoformat(cached["checked_at"]) > UNKNOWN_RETRY
    except (TypeError, ValueError):
        return True
async def identify_torrents(torrents: list[dict[str, Any]]) -> None:
    named = {h: str(t.get("name") or "") for t in torrents if HASH_PATTERN.fullmatch(h := str(t.get("hashString") or "").lower())}
    with connect() as conn:
        cached = queries.torrent_media(conn, list(named))
    now = datetime.now(timezone.utc)
    wanted = {h: n for h, n in named.items() if _needs_lookup(cached.get(h), now)}
    if not wanted or not (settings.mp_base_url and settings.mp_api_key):
        return
    client = MoviePilotClient()
    try:
        for page in range(1, HISTORY_MAX_PAGES + 1):
            records = await client.download_history(page, HISTORY_PAGE_SIZE)
            for rec in records:
                th = str(rec.get("download_hash") or "").lower()
                if th in wanted and rec.get("title"):
                    with connect() as conn:
                        queries.remember_torrent_media(
                            conn, th, title=str(rec["title"]), year=_year(rec.get("year")), tmdb_id=_history_tmdb_id(rec),
                            poster_path=tmdb_poster_path(rec.get("poster")), source="moviepilot",
                            media_type=media_kind(rec.get("type")) or ("tv" if looks_like_series(rec.get("torrent_name") or wanted.get(th)) else None),
                        )
                    wanted.pop(th)
            if not wanted or len(records) < HISTORY_PAGE_SIZE:
                break
    except Exception as exc:
        event_logger().warning("downloads_step_failed", extra={"stage": "history_lookup", "error": safe_error(exc)})
    slots = asyncio.Semaphore(3)
    async def recognize(th: str, name: str) -> None:
        async with slots:
            try:
                media = await client.recognize(name)
            except Exception:
                return
        with connect() as conn:
            queries.remember_torrent_media(
                conn, th, title=str(media["title"]) if media else None, year=_year(media.get("year")) if media else None,
                tmdb_id=to_int(media.get("tmdb_id")) or None if media else None, poster_path=tmdb_poster_path(media.get("poster_path")) if media else None,
                source="recognize" if media else "none", media_type=(media_kind(media.get("type")) or ("tv" if looks_like_series(name) else None)) if media else None,
            )
    await asyncio.gather(*(recognize(th, n) for th, n in list(wanted.items())[:RECOGNIZE_PER_REQUEST]))
async def enrich_torrent_media(hashes: list[str]) -> int:
    if not settings.tmdb_api_key or not hashes:
        return 0
    with connect() as conn:
        gaps = queries.torrent_media_gaps(conn, hashes)
    now, slots, filled = time.monotonic(), asyncio.Semaphore(3), 0
    wanted = [k for k in gaps if now - _enrich_tried.get(k, -ENRICH_RETRY_SECONDS) >= ENRICH_RETRY_SECONDS]
    async def fetch(key: tuple[str, int]) -> None:
        nonlocal filled
        kind, tmdb_id = key
        _enrich_tried[key] = time.monotonic()
        async with slots:
            try:
                details = await (TMDBClient().tv_details(tmdb_id) if kind == "tv" else TMDBClient().movie_details(tmdb_id))
            except Exception:
                return
        title = str(details.get("name") or details.get("title") or details.get("original_name") or details.get("original_title") or "").strip() or None
        with connect() as conn:
            queries.fill_torrent_media(conn, gaps[key], title=title, year=_year(details.get("first_air_date") or details.get("release_date")), poster_path=tmdb_poster_path(details.get("poster_path")))
        filled += 1
    await asyncio.gather(*(fetch(k) for k in wanted[:ENRICH_PER_REQUEST]))
    return filled
def _listed_movie(listed: dict[int, dict[str, Any]], entry: dict[str, Any] | None) -> dict[str, Any] | None:
    return listed.get(to_int(entry.get("tmdb_id"))) if entry and entry.get("media_type") == "movie" else None
def _kind(torrent: dict[str, Any], film: dict[str, Any] | None, media: dict[str, Any] | None) -> str | None:
    if film:
        return "movie"
    if media and media.get("media_type") in ("movie", "tv"):
        return str(media["media_type"])
    return "tv" if looks_like_series(torrent.get("name")) else None
def download_item(torrent: dict[str, Any], film: dict[str, Any] | None, media: dict[str, Any] | None = None, *, submitted_hr: bool = False) -> dict[str, Any]:
    info, th = torrent_state(torrent), str(torrent.get("hashString") or "").lower()
    known = media if not film and media and media.get("title") else None
    size, left, ratio = to_int(torrent.get("sizeWhenDone") or torrent.get("totalSize")), to_int(torrent.get("leftUntilDone")), torrent.get("uploadRatio")
    return {
        "hash": str(torrent.get("hashString") or ""), "name": str(torrent.get("name") or ""), "media_type": _kind(torrent, film, media),
        "film_id": to_int(film["id"]) if film else None,
        "film_title": str(film.get("tmdb_title") or film.get("chinese_title") or film.get("original_title")) if film else (str(known["title"]) if known else None),
        "film_year": (to_int(film.get("tmdb_year") or film.get("year")) or None) if film else (known.get("year") if known else None),
        "poster_url": poster_url(film) if film else (signed_media_url(f"/api/downloads/{th}/poster") if known and known.get("poster_path") else None),
        "site": (film.get("submitted_site") if film else None) or _site(torrent.get("labels")),
        "hit_and_run": submitted_hr or any(str(t).strip().casefold() == "hr" for t in (torrent.get("labels") or ())) or bool(film and film.get("submitted_hit_and_run")),
        "state": info["state"], "percent": info["percent"], "size": size, "downloaded": max(0, size - left) if size else 0,
        "rate_down": info["rate_bps"], "rate_up": to_int(torrent.get("rateUpload")), "eta_seconds": info["eta_seconds"],
        "seeders": info["peers"], "leechers": to_int(torrent.get("peersGettingFromUs")),
        "ratio": round(float(ratio), 2) if isinstance(ratio, (int, float)) and ratio >= 0 else None,
        "added_at": _iso(torrent.get("addedDate")), "done_at": _iso(torrent.get("doneDate")), "error": info["error"], "tracker_error": info.get("tracker_error"),
    }
def _is_video_torrent(torrent: dict[str, Any]) -> bool:
    files = torrent.get("files")
    if not isinstance(files, list) or not files:
        return True
    for entry in files:
        name = str(entry.get("name") or "").strip().lower() if isinstance(entry, dict) else str(entry or "").strip().lower()
        if "." in name and f".{name.rsplit('.', 1)[-1]}" in VIDEO_EXTENSIONS:
            return True
    return False
def _read_failure(exc: Exception) -> str:
    text = str(exc).strip()
    return "读取超时（Transmission 响应太慢，可能正在忙）" if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) or not text else sanitize_sensitive_text(text, 200)
async def downloads_overview() -> dict[str, Any]:
    global _last_overview
    client = TransmissionClient()
    if not client.base_url:
        return {"configured": False, "error": "未配置 Transmission", "items": [], "summary": None, "web_url": None, "checked_at": utc_now()}
    try:
        data = await asyncio.wait_for(client.overview(), timeout=OVERVIEW_TIMEOUT_SECONDS)
    except Exception as exc:
        reason = _read_failure(exc)
        if _last_overview is not None and time.monotonic() - _last_overview[0] <= OVERVIEW_STALE_SECONDS:
            return {**_last_overview[1], "error": f"无法读取 Transmission：{reason}。下面是 {int(time.monotonic() - _last_overview[0])} 秒前的数据，仅供查看。"}
        return {"configured": True, "error": f"无法读取 Transmission：{reason}", "items": [], "summary": None, "web_url": client.web_url(), "checked_at": utc_now()}
    by_hash, by_name, films = _film_index()
    matched = [
        (t, f) for t, f in zip(data["torrents"], await _match_films(data["torrents"], by_hash, by_name, films))
        if f is not None or _is_video_torrent(t)
    ]
    unknown = [t for t, f in matched if f is None]
    unknown_hashes = [str(t.get("hashString") or "").lower() for t in unknown]
    for stage, coro in (("identify_torrents", identify_torrents(unknown)), ("enrich_media", enrich_torrent_media(unknown_hashes))):
        try:
            await asyncio.wait_for(coro, timeout=IDENTIFY_TIMEOUT_SECONDS)
        except Exception as exc:
            event_logger().warning("downloads_step_failed", extra={"stage": stage, "error": safe_error(exc)})
    with connect() as conn:
        media = queries.torrent_media(conn, unknown_hashes)
        hr_hashes = queries.submitted_hr_hashes(conn)
        listed = queries.films_by_tmdb(conn, sorted({to_int(e["tmdb_id"]) for e in media.values() if e.get("tmdb_id") and e.get("media_type") == "movie"}))
    items = [
        download_item(t, f or _listed_movie(listed, media.get(th)), media.get(th), submitted_hr=th in hr_hashes)
        for t, f in matched for th in (str(t.get("hashString") or "").lower(),)
    ]
    items.sort(key=lambda i: (STATE_ORDER[i["state"]], -(datetime.fromisoformat(i["added_at"]).timestamp() if i["added_at"] else 0)))
    counts = {**{s: sum(1 for i in items if i["state"] == s) for s in STATES}, "tracker_error": sum(1 for i in items if i.get("tracker_error"))}
    result = {
        "configured": True, "error": None, "items": items, "web_url": client.web_url(), "checked_at": utc_now(),
        "summary": {
            "total": len(items), "counts": counts, "download_bps": to_int(data["download_bps"]),
            "upload_bps": to_int(data["upload_bps"]), "free_bytes": to_int(data["free_bytes"]) if data["free_bytes"] is not None else None,
        },
    }
    _last_overview = (time.monotonic(), result)
    return result
