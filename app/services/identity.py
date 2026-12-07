"""等待资源的影片对 TMDB 识别做二次核实：只打标记，不自动改。"""
from __future__ import annotations
import json
from datetime import datetime, timedelta
from typing import Any
from ..clients import TMDBClient
from ..config import settings
from ..database import connect
from ..logs import event_logger
from ..security import safe_error
from ..util import to_int, utc_now
from .recognition import _title_overlaps, is_year_close
IDENTITY_RECHECK_DAYS, IDENTITY_CHECKS_PER_RUN = 7, 5
def _brief(media: dict[str, Any]) -> dict[str, Any]:
    rel = str(media.get("release_date") or "")[:4]
    return {"tmdb_id": to_int(media.get("id")), "title": str(media.get("title") or media.get("original_title") or "").strip(), "year": to_int(rel) if rel.isdigit() else None}
async def check_identity(item: dict[str, Any]) -> dict[str, Any]:
    tmdb_id, source_tmdb = to_int(item.get("tmdb_id")), to_int(item.get("source_tmdb_id"))
    imdb, tmdb_imdb = str(item.get("imdb_id") or "").strip(), str(item.get("tmdb_imdb_id") or "").strip()
    current, client = f"《{item.get('tmdb_title') or item.get('tmdb_original_title') or tmdb_id}》", TMDBClient()
    if source_tmdb and source_tmdb != tmdb_id:
        return {"ok": False, "reason": f"片单来源给出的 TMDB 编号是 {source_tmdb}，当前识别为 {tmdb_id}（{current}）", "suggested": _brief(await client.movie_details(source_tmdb))}
    if imdb and tmdb_imdb and imdb == tmdb_imdb:
        return {"ok": True}
    if imdb:
        results = await client.find_by_imdb(imdb)
        if results and not any(to_int(e.get("id")) == tmdb_id for e in results):
            return {"ok": False, "reason": f"片单的 IMDb 编号 {imdb} 在 TMDB 上对应另一部影片，当前识别为 {current}", "suggested": _brief(results[0])}
        if results:
            return {"ok": True}
    names = [str(v) for v in (item.get("original_title"), item.get("chinese_title")) if v]
    media = {"title": item.get("tmdb_title"), "original_title": item.get("tmdb_original_title")}
    if not is_year_close(str(item.get("year") or "") or None, str(item.get("tmdb_year") or "") or None):
        return {"ok": False, "reason": f"片单年份 {item.get('year')} 与当前识别 {current} 的年份 {item.get('tmdb_year')} 不符", "suggested": None}
    if names and not any(_title_overlaps(n, media) for n in names):
        return {"ok": False, "reason": f"片单片名《{names[0]}》与当前识别 {current} 对不上", "suggested": None}
    return {"ok": True}
def identity_flag(item: dict[str, Any]) -> dict[str, Any] | None:
    try:
        data = json.loads(item.get("identity_check") or "null")
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("ok") is not False or to_int(data.get("tmdb_id")) != to_int(item.get("tmdb_id")):
        return None
    return {"reason": str(data.get("reason") or ""), "suggested": data.get("suggested") or None}
def _needs_check(item: dict[str, Any], now: str) -> bool:
    try:
        data = json.loads(item.get("identity_check") or "null")
        return not isinstance(data, dict) or to_int(data.get("tmdb_id")) != to_int(item.get("tmdb_id")) or datetime.fromisoformat(str(data.get("checked_at"))) < datetime.fromisoformat(now) - timedelta(days=IDENTITY_RECHECK_DAYS)
    except (TypeError, ValueError):
        return True
async def verify_waiting_identities(waiting: list[dict[str, Any]]) -> int:
    if not settings.tmdb_api_key:
        return 0
    now, flagged, done = utc_now(), 0, 0
    for item in waiting:
        if done >= IDENTITY_CHECKS_PER_RUN:
            break
        if not to_int(item.get("tmdb_id")) or not _needs_check(item, now):
            continue
        try:
            result = await check_identity(item)
        except Exception as exc:
            event_logger().warning("identity_check_failed", extra={"stage": "identity", "error": safe_error(exc)})
            continue
        done += 1
        with connect() as conn:
            conn.execute("UPDATE playlist_items SET identity_check=? WHERE id=? AND tmdb_id IS ?", (json.dumps({**result, "tmdb_id": to_int(item.get("tmdb_id")), "checked_at": now}, ensure_ascii=False), item["id"], item.get("tmdb_id")))
        flagged += not result["ok"]
    return flagged
