"""影片、片单与站点展示用的查询。"""
from __future__ import annotations
from typing import Any
from ..database import db_read_version
from ..util import rows_to_dicts, to_int, utc_now
_PLAYLIST_ITEMS_CACHE: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
FILM_ITEM_COLUMNS = (
    "i.id,i.playlist_id,i.rank_no,i.imdb_id,i.original_title,i.year,i.chinese_title,"
    "i.tmdb_id,i.tmdb_title,i.tmdb_original_title,i.tmdb_year,i.tmdb_imdb_id,i.tmdb_poster_path,i.fanart_poster_url,"
    "i.source_tmdb_id,i.source_ref,i.fanart_backdrop_url,i.tmdb_backdrop_path,i.emby_item_id,i.emby_image_tag,"
    "i.library_state,i.library_tier,i.library_size,i.library_copies,i.watched,i.library_checked_at,"
    "i.wait_streak,i.next_search_at,i.failure_dismissed_id,i.candidates_cleared_at,i.identity_check"
)
ARTWORK_COLUMNS = frozenset({"tmdb_poster_path", "tmdb_original_language", "fanart_poster_url", "fanart_backdrop_url", "tmdb_backdrop_path"})
def playlist_summaries(conn: Any) -> list[dict[str, Any]]:
    return rows_to_dicts(conn.execute(
        "SELECT p.id,p.name,p.source_type,COUNT(i.id) AS item_count,COALESCE(SUM(i.watched=1),0) AS watched_count "
        "FROM playlists p LEFT JOIN playlist_items i ON i.playlist_id=p.id GROUP BY p.id ORDER BY p.position,p.id"
    ).fetchall())
def playlist_items(conn: Any, playlist_id: int | None) -> list[dict[str, Any]]:
    key = (db_read_version(conn), playlist_id)
    if (cached := _PLAYLIST_ITEMS_CACHE.get(key)) is not None:
        return [dict(r) for r in cached]
    rows = conn.execute(
        f"SELECT {FILM_ITEM_COLUMNS} FROM playlist_items i JOIN playlists p ON p.id=i.playlist_id ORDER BY p.position,p.id,i.rank_no"  # nosec B608
        if playlist_id is None else f"SELECT {FILM_ITEM_COLUMNS} FROM playlist_items i WHERE i.playlist_id=? ORDER BY i.rank_no",  # nosec B608
        () if playlist_id is None else (playlist_id,),
    ).fetchall()
    result = rows_to_dicts(rows)
    if len(_PLAYLIST_ITEMS_CACHE) > 16:
        _PLAYLIST_ITEMS_CACHE.clear()
    _PLAYLIST_ITEMS_CACHE[key] = result
    return [dict(r) for r in result]
def film_item(conn: Any, item_id: int, *, with_playlist: bool = False) -> dict[str, Any] | None:
    sql = (
        f"SELECT {FILM_ITEM_COLUMNS}, i.tmdb_overview, p.name AS playlist_name FROM playlist_items i JOIN playlists p ON p.id=i.playlist_id WHERE i.id=?"
        if with_playlist else f"SELECT {FILM_ITEM_COLUMNS}, i.tmdb_overview FROM playlist_items i WHERE i.id=?"
    )
    row = conn.execute(sql, (item_id,)).fetchone()  # nosec B608
    return dict(row) if row else None
def submitted_downloads(conn: Any, item_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    if not item_ids:
        return {}
    grouped: dict[int, list[dict[str, Any]]] = {}
    for r in conn.execute(
        f"SELECT playlist_item_id,submission_hash,site_name FROM download_history WHERE success=1 AND submission_hash IS NOT NULL AND submission_hash!='' AND playlist_item_id IN ({','.join('?' for _ in item_ids)}) ORDER BY id DESC",  # nosec B608
        item_ids,
    ).fetchall():
        grouped.setdefault(int(r["playlist_item_id"]), []).append(dict(r))
    return grouped
def search_summary(conn: Any, item_id: int) -> dict[str, Any] | None:
    latest = conn.execute("SELECT MAX(task_id) AS task_id FROM search_attempts WHERE playlist_item_id=?", (item_id,)).fetchone()
    if not latest or latest["task_id"] is None:
        return None
    s = conn.execute(
        "SELECT COUNT(*) AS total, SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS succeeded, SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed, "
        "SUM(result_count) AS results, MAX(finished_at) AS finished_at FROM search_attempts WHERE playlist_item_id=? AND task_id=?",
        (item_id, latest["task_id"]),
    ).fetchone()
    return {"task_id": to_int(latest["task_id"]), "sites": to_int(s["total"] or 0), "succeeded": to_int(s["succeeded"] or 0), "failed": to_int(s["failed"] or 0), "results": to_int(s["results"] or 0), "finished_at": s["finished_at"]}
def film_artwork(conn: Any, item_id: int) -> dict[str, Any] | None:
    row = conn.execute(f"SELECT tmdb_id,emby_item_id,emby_image_tag,{','.join(sorted(ARTWORK_COLUMNS))} FROM playlist_items WHERE id=?", (item_id,)).fetchone()  # nosec B608
    return dict(row) if row else None
def remember_artwork(conn: Any, item_id: int, tmdb_id: int, column: str, value: str) -> None:
    if column not in ARTWORK_COLUMNS:
        raise ValueError(f"unknown artwork column: {column}")
    conn.execute(f"UPDATE playlist_items SET {column}=? WHERE id=? AND tmdb_id=?", (value, item_id, tmdb_id))  # nosec B608
def remember_overview(conn: Any, item_id: int, tmdb_id: int, overview: str, *, only_if_missing: bool = False) -> None:
    cond = " AND tmdb_overview IS NULL" if only_if_missing else ""
    conn.execute(f"UPDATE playlist_items SET tmdb_overview=? WHERE id=? AND tmdb_id=?{cond}", (overview, item_id, tmdb_id))  # nosec B608
def item_ids_by_tmdb(conn: Any, tmdb_id: int) -> list[int]:
    return [int(r[0]) for r in conn.execute("SELECT id FROM playlist_items WHERE tmdb_id=? AND library_state!='in_library'", (tmdb_id,)).fetchall()]
def films_awaiting_library(conn: Any, limit: int, item_ids: list[int] | None = None) -> list[dict[str, Any]]:
    scope = f" AND id IN ({','.join('?' for _ in item_ids)})" if item_ids is not None else ""
    return rows_to_dicts(conn.execute(
        f"SELECT * FROM playlist_items WHERE library_state!='in_library' AND tmdb_id IS NOT NULL{scope} ORDER BY library_checked_at IS NOT NULL, library_checked_at LIMIT ?",  # nosec B608
        (*(item_ids or []), limit),
    ).fetchall())
def films_owned_due(conn: Any, limit: int, checked_before: str) -> list[dict[str, Any]]:
    return rows_to_dicts(conn.execute(
        "SELECT * FROM playlist_items WHERE library_state='in_library' AND tmdb_id IS NOT NULL AND (library_checked_at IS NULL OR library_checked_at<?) ORDER BY library_checked_at IS NOT NULL, library_checked_at LIMIT ?",
        (checked_before, limit),
    ).fetchall())
def save_library_state(conn: Any, item_id: int, state: str, emby_item_id: str | None, image_tag: str | None, facts: dict[str, Any] | None = None) -> None:
    now = utc_now()
    if state == "unknown":
        conn.execute(
            "UPDATE playlist_items SET library_state=?,library_checked_at=?,emby_item_id=?,emby_image_tag=?,library_tier=NULL,library_size=NULL,library_copies=NULL WHERE id=? AND library_state!='in_library'",
            (state, now, emby_item_id, image_tag, item_id),
        )
    elif state == "in_library" and facts is None:
        conn.execute("UPDATE playlist_items SET library_state=?,library_checked_at=?,emby_item_id=?,emby_image_tag=? WHERE id=?", (state, now, emby_item_id, image_tag, item_id))
    else:
        conn.execute(
            "UPDATE playlist_items SET library_state=?,library_checked_at=?,emby_item_id=?,emby_image_tag=?,library_tier=?,library_size=?,library_copies=? WHERE id=?",
            (state, now, emby_item_id, image_tag, facts["tier"] if facts else None, facts["size"] if facts else None, facts["copies"] if facts else None, item_id),
        )
def library_overview(conn: Any, playlist_id: int | None) -> dict[str, Any]:
    where = "library_state='in_library'" + (" AND playlist_id=?" if playlist_id is not None else "")
    unique: dict[Any, Any] = {}
    for r in conn.execute(f"SELECT id,tmdb_id,library_tier,library_copies,library_size FROM playlist_items WHERE {where} ORDER BY library_checked_at IS NULL, library_checked_at DESC", (playlist_id,) if playlist_id is not None else ()).fetchall():  # nosec B608
        unique.setdefault(r["tmdb_id"] or f"item-{r['id']}", r)
    rows = list(unique.values())
    tiers = {"2160": 0, "1080": 0, "720": 0, "480": 0, "unknown": 0}
    for r in rows:
        k = str(r["library_tier"]) if r["library_tier"] else "unknown"
        tiers[k] = tiers.get(k, 0) + 1
    return {
        "in_library": len(rows), "tiers": tiers, "duplicates": sum((r["library_copies"] or 0) > 1 for r in rows),
        "upgradable": sum(bool(r["library_tier"] and r["library_tier"] < 2160) for r in rows),
        "total_size": sum(int(r["library_size"] or 0) for r in rows), "sized": sum(bool(r["library_size"]) for r in rows),
    }
