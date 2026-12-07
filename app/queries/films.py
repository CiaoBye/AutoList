"""影片、片单与站点展示用的查询。"""

from __future__ import annotations

from typing import Any

from ..database import db_read_version
from ..util import rows_to_dicts, to_int, utc_now

_PLAYLIST_ITEMS_CACHE: dict[tuple[Any, ...], list[dict[str, Any]]] = {}

FILM_ITEM_COLUMNS = """i.id,i.playlist_id,i.rank_no,i.imdb_id,i.original_title,i.year,i.chinese_title,
    i.tmdb_id,i.tmdb_title,i.tmdb_original_title,i.tmdb_year,i.tmdb_imdb_id,i.tmdb_poster_path,i.fanart_poster_url,
    i.source_tmdb_id,i.source_ref,i.fanart_backdrop_url,i.tmdb_backdrop_path,
    i.emby_item_id,i.emby_image_tag,i.library_state,i.library_tier,i.library_size,i.library_copies,i.watched,i.library_checked_at,i.wait_streak,i.next_search_at,i.failure_dismissed_id,i.candidates_cleared_at,i.identity_check"""


def playlist_summaries(conn: Any) -> list[dict[str, Any]]:
    return rows_to_dicts(conn.execute(
        """SELECT p.id,p.name,p.source_type,COUNT(i.id) AS item_count,COALESCE(SUM(i.watched=1),0) AS watched_count FROM playlists p
           LEFT JOIN playlist_items i ON i.playlist_id=p.id GROUP BY p.id ORDER BY p.position,p.id"""
    ).fetchall())


def playlist_items(conn: Any, playlist_id: int | None) -> list[dict[str, Any]]:
    """片单里的影片（按序号）；不指定片单时按片单顺序列出全部影片。"""
    key = (db_read_version(conn), playlist_id)
    cached = _PLAYLIST_ITEMS_CACHE.get(key)
    if cached is not None:
        return [dict(row) for row in cached]
    if playlist_id is None:
        rows = conn.execute(
            f"""SELECT {FILM_ITEM_COLUMNS} FROM playlist_items i JOIN playlists p ON p.id=i.playlist_id
                ORDER BY p.position,p.id,i.rank_no"""  # nosec B608
        ).fetchall()
    else:
        rows = conn.execute(
            f"SELECT {FILM_ITEM_COLUMNS} FROM playlist_items i WHERE i.playlist_id=? ORDER BY i.rank_no",  # nosec B608
            (playlist_id,),
        ).fetchall()
    result = rows_to_dicts(rows)
    if len(_PLAYLIST_ITEMS_CACHE) > 16:
        _PLAYLIST_ITEMS_CACHE.clear()
    _PLAYLIST_ITEMS_CACHE[key] = result
    return [dict(row) for row in result]


def film_item(conn: Any, item_id: int, *, with_playlist: bool = False) -> dict[str, Any] | None:
    if with_playlist:
        row = conn.execute(
            f"""SELECT {FILM_ITEM_COLUMNS}, p.name AS playlist_name FROM playlist_items i
                JOIN playlists p ON p.id=i.playlist_id WHERE i.id=?""",  # nosec B608
            (item_id,),
        ).fetchone()
    else:
        row = conn.execute(f"SELECT {FILM_ITEM_COLUMNS} FROM playlist_items i WHERE i.id=?", (item_id,)).fetchone()  # nosec B608
    return dict(row) if row else None


def submitted_downloads(conn: Any, item_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    """每部影片成功提交过的下载（种子 hash 与站点），新的在前。"""
    if not item_ids:
        return {}
    marks = ",".join("?" for _ in item_ids)
    grouped: dict[int, list[dict[str, Any]]] = {}
    for row in conn.execute(
        f"""SELECT playlist_item_id,submission_hash,site_name FROM download_history
            WHERE success=1 AND submission_hash IS NOT NULL AND submission_hash!='' AND playlist_item_id IN ({marks})
            ORDER BY id DESC""",  # nosec B608
        item_ids,
    ).fetchall():
        grouped.setdefault(int(row["playlist_item_id"]), []).append(dict(row))
    return grouped


def search_summary(conn: Any, item_id: int) -> dict[str, Any] | None:
    """这部影片最近一次寻片的站点尝试汇总。"""
    latest = conn.execute(
        "SELECT MAX(task_id) AS task_id FROM search_attempts WHERE playlist_item_id=?", (item_id,),
    ).fetchone()
    if not latest or latest["task_id"] is None:
        return None
    summary = conn.execute(
        """SELECT COUNT(*) AS total,
                  SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS succeeded,
                  SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed,
                  SUM(result_count) AS results, MAX(finished_at) AS finished_at
           FROM search_attempts WHERE playlist_item_id=? AND task_id=?""",
        (item_id, latest["task_id"]),
    ).fetchone()
    return {
        "task_id": to_int(latest["task_id"]),
        "sites": to_int(summary["total"] or 0),
        "succeeded": to_int(summary["succeeded"] or 0),
        "failed": to_int(summary["failed"] or 0),
        "results": to_int(summary["results"] or 0),
        "finished_at": summary["finished_at"],
    }


# 海报与剧照查到后记在影片上：None = 还没查过，'' = 查过但没有。
ARTWORK_COLUMNS = frozenset({
    "tmdb_poster_path", "tmdb_original_language", "fanart_poster_url", "fanart_backdrop_url", "tmdb_backdrop_path",
})


def film_artwork(conn: Any, item_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        f"SELECT tmdb_id,emby_item_id,emby_image_tag,{','.join(sorted(ARTWORK_COLUMNS))} FROM playlist_items WHERE id=?",  # nosec B608
        (item_id,),
    ).fetchone()
    return dict(row) if row else None


def remember_artwork(conn: Any, item_id: int, tmdb_id: int, column: str, value: str) -> None:
    """记下查到的海报、剧照或原语言；影片在此期间被改识别为别的 TMDB 编号时不写入。"""
    if column not in ARTWORK_COLUMNS:
        raise ValueError(f"unknown artwork column: {column}")
    conn.execute(f"UPDATE playlist_items SET {column}=? WHERE id=? AND tmdb_id=?", (value, item_id, tmdb_id))  # nosec B608


def item_ids_by_tmdb(conn: Any, tmdb_id: int) -> list[int]:
    """片单里（含各份片单）这个 TMDB 编号对应的、尚未入馆的影片。"""
    return [int(row[0]) for row in conn.execute(
        "SELECT id FROM playlist_items WHERE tmdb_id=? AND library_state!='in_library'", (tmdb_id,),
    ).fetchall()]


def films_awaiting_library(conn: Any, limit: int, item_ids: list[int] | None = None) -> list[dict[str, Any]]:
    """已识别、Emby 里还没有实体文件的影片，最久没查过的在前。

    不限于经 AutoList 提交的：在 MoviePilot 里手动下载、整理进 Emby 的影片（如《热带疾病》）也要能入馆。"""
    scope = f" AND id IN ({','.join('?' for _ in item_ids)})" if item_ids is not None else ""
    return rows_to_dicts(conn.execute(
        f"""SELECT * FROM playlist_items WHERE library_state!='in_library' AND tmdb_id IS NOT NULL{scope}
           ORDER BY library_checked_at IS NOT NULL, library_checked_at LIMIT ?""",  # nosec B608
        (*(item_ids or []), limit),
    ).fetchall())


def films_owned_due(conn: Any, limit: int, checked_before: str) -> list[dict[str, Any]]:
    """已入馆、上次向 Emby 核对早于 ``checked_before`` 的影片，最久没查过的在前（每日复查）。"""
    return rows_to_dicts(conn.execute(
        """SELECT * FROM playlist_items WHERE library_state='in_library' AND tmdb_id IS NOT NULL
           AND (library_checked_at IS NULL OR library_checked_at<?)
           ORDER BY library_checked_at IS NOT NULL, library_checked_at LIMIT ?""",
        (checked_before, limit),
    ).fetchall())


def save_library_state(
    conn: Any, item_id: int, state: str, emby_item_id: str | None, image_tag: str | None,
    facts: dict[str, Any] | None = None,
) -> None:
    """写入入馆状态。瞬时报错（unknown）不覆盖已入馆状态与元数据；不在馆里时清空画质、体积与版本数。"""
    if state == "unknown":
        conn.execute(
            """UPDATE playlist_items SET library_state=?,library_checked_at=?,emby_item_id=?,emby_image_tag=?,
               library_tier=NULL,library_size=NULL,library_copies=NULL WHERE id=? AND library_state!='in_library'""",
            (state, utc_now(), emby_item_id, image_tag, item_id),
        )
        return
    if state == "in_library" and facts is None:
        conn.execute(
            "UPDATE playlist_items SET library_state=?,library_checked_at=?,emby_item_id=?,emby_image_tag=? WHERE id=?",
            (state, utc_now(), emby_item_id, image_tag, item_id),
        )
        return
    conn.execute(
        """UPDATE playlist_items SET library_state=?,library_checked_at=?,emby_item_id=?,emby_image_tag=?,
           library_tier=?,library_size=?,library_copies=? WHERE id=?""",
        (state, utc_now(), emby_item_id, image_tag, facts["tier"] if facts else None,
         facts["size"] if facts else None, facts["copies"] if facts else None, item_id),
    )


def library_overview(conn: Any, playlist_id: int | None) -> dict[str, Any]:
    """已入馆影片的画质分布、重复版本数与体积合计（可限定片单）。"""
    where = "library_state='in_library'" + (" AND playlist_id=?" if playlist_id is not None else "")
    params = (playlist_id,) if playlist_id is not None else ()
    # 同一部影片在多个片单里是同一份文件：按 TMDB 编号只算一次（取最近核对过的那条）。
    unique: dict[Any, Any] = {}
    for row in conn.execute(
        f"""SELECT id,tmdb_id,library_tier,library_copies,library_size FROM playlist_items WHERE {where}
            ORDER BY library_checked_at IS NULL, library_checked_at DESC""", params,  # nosec B608
    ).fetchall():
        unique.setdefault(row["tmdb_id"] or f"item-{row['id']}", row)
    rows = list(unique.values())
    tiers: dict[str, int] = {"2160": 0, "1080": 0, "720": 0, "480": 0, "unknown": 0}
    for row in rows:
        key = str(row["library_tier"]) if row["library_tier"] else "unknown"
        tiers[key] = tiers.get(key, 0) + 1
    return {
        "in_library": len(rows),
        "tiers": tiers,
        "duplicates": sum(1 for row in rows if (row["library_copies"] or 0) > 1),
        "upgradable": sum(1 for row in rows if row["library_tier"] and row["library_tier"] < 2160),
        "total_size": sum(int(row["library_size"] or 0) for row in rows),
        "sized": sum(1 for row in rows if row["library_size"]),
    }
