"""补全：已入馆影片所属的 TMDB 系列、导演的全部作品里，馆里还缺哪些；缺的可以直接加进自动管理的“补全”片单并开始寻片。

“补全”片单是系统自动维护的：第一次用到时创建，之后寻片、挑选、提交、入馆都沿用现有流程，使用者不用管理它。
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx
from fastapi import HTTPException

from ..clients import TMDBClient
from ..config import settings
from ..database import connect
from ..logs import event_logger
from ..queries.search import insert_search_task
from ..queries.sites import searchable_site_ids
from ..security import safe_error
from ..tasks import SEARCH
from ..util import to_int, utc_now
from .recognition import has_han, persist_tmdb_item

COLLECTION_BATCH = 15  # 每次同步最多读多少部影片的系列信息
PARTS_BATCH = 10  # 每次同步最多刷新多少个系列的影片列表
PARTS_TTL = timedelta(days=7)
COMPLETION_SOURCE = "completion"
COMPLETION_PLAYLIST_NAME = "补全"
MAX_ADD = 30


# ---------- 后台扫描（随同步分批进行） ----------

def _collection_id(details: dict[str, Any]) -> int:
    return to_int((details.get("belongs_to_collection") or {}).get("id") or 0)


def _not_found(exc: Exception) -> bool:
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 404


# 其他读取失败（网络、限流、TMDB 故障）按编号退避：1 小时、6 小时、1 天，之后每天一次；只在第一次失败时写警告，
# 失败的编号在退避期间不占每批的名额。进程内记录即可，重启后重新开始。
FAILURE_BACKOFF_HOURS = (1, 6, 24)
_failures: dict[tuple[str, int], tuple[int, float]] = {}


def _due(kind: str, key: int, now: float) -> bool:
    entry = _failures.get((kind, key))
    return entry is None or now >= entry[1]


def _record_failure(kind: str, key: int, event: str, exc: Exception) -> None:
    count = _failures.get((kind, key), (0, 0.0))[0] + 1
    hours = FAILURE_BACKOFF_HOURS[min(count, len(FAILURE_BACKOFF_HOURS)) - 1]
    _failures[(kind, key)] = (count, time.monotonic() + hours * 3600)
    if count == 1:
        event_logger().warning(event, extra={f"{kind}_id": key, "error": safe_error(exc), "retry_hours": hours})


async def scan_collections() -> int:
    """读已入片单影片的 TMDB 系列编号，并刷新用到的系列的影片列表；每次只做一小批，返回这一批处理的数量。"""
    if not settings.tmdb_api_key:
        return 0
    now = time.monotonic()
    with connect() as conn:
        pending = [int(row[0]) for row in conn.execute(
            "SELECT DISTINCT tmdb_id FROM playlist_items WHERE tmdb_id IS NOT NULL AND collection_id IS NULL",
        ).fetchall()]
    pending = [tmdb_id for tmdb_id in pending if _due("tmdb", tmdb_id, now)][:COLLECTION_BATCH]
    semaphore = asyncio.Semaphore(3)
    client = TMDBClient()

    async def read(tmdb_id: int) -> tuple[int, int | None]:
        async with semaphore:
            try:
                return tmdb_id, _collection_id(await client.movie_details(tmdb_id))
            except Exception as exc:
                if _not_found(exc):
                    return tmdb_id, 0  # TMDB 已删除这部影片：当作不属于任何系列，不再重试
                _record_failure("tmdb", tmdb_id, "completion_collection_failed", exc)
                return tmdb_id, None

    done = 0
    for tmdb_id, collection_id in await asyncio.gather(*(read(tmdb_id) for tmdb_id in pending)):
        if collection_id is None:
            continue  # 这次没读到，退避后再试
        _failures.pop(("tmdb", tmdb_id), None)
        with connect() as conn:
            conn.execute("UPDATE playlist_items SET collection_id=? WHERE tmdb_id=?", (collection_id, tmdb_id))
        done += 1
    return done + await refresh_collection_parts()


async def refresh_collection_parts() -> int:
    """读（或每 7 天刷新）有影片入馆的系列的全部影片，存在 tmdb_collections 里。"""
    cutoff = (datetime.now(timezone.utc) - PARTS_TTL).isoformat()
    now = time.monotonic()
    with connect() as conn:
        stale = [int(row[0]) for row in conn.execute(
            """SELECT DISTINCT p.collection_id FROM playlist_items p LEFT JOIN tmdb_collections c ON c.id=p.collection_id
               WHERE p.collection_id>0 AND (c.id IS NULL OR c.fetched_at<?)""", (cutoff,),
        ).fetchall()]
    stale = [collection_id for collection_id in stale if _due("collection", collection_id, now)][:PARTS_BATCH]
    client = TMDBClient()
    refreshed = 0
    for collection_id in stale:
        try:
            data = await client.collection_details(collection_id)
        except Exception as exc:
            if _not_found(exc):
                # TMDB 已删除这个系列：这些影片改记为不属于任何系列，不再每次同步都去读。
                event_logger().info("completion_collection_missing", extra={"collection_id": collection_id})
                with connect() as conn:
                    conn.execute("UPDATE playlist_items SET collection_id=0 WHERE collection_id=?", (collection_id,))
                    conn.execute("DELETE FROM tmdb_collections WHERE id=?", (collection_id,))
                continue
            _record_failure("collection", collection_id, "completion_parts_failed", exc)
            continue
        _failures.pop(("collection", collection_id), None)
        parts = [
            {"id": to_int(part.get("id")), "title": part.get("title") or part.get("original_title") or "",
             "original_title": part.get("original_title") or "", "release_date": part.get("release_date") or "",
             "vote_count": to_int(part.get("vote_count") or 0)}
            for part in data.get("parts") or [] if part.get("id")
        ]
        with connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO tmdb_collections(id,name,parts_json,fetched_at) VALUES(?,?,?,?)",
                (collection_id, str(data.get("name") or ""), json.dumps(parts, ensure_ascii=False), utc_now()),
            )
        refreshed += 1
    return refreshed


# ---------- 读取：缺哪些 ----------

def library_index(conn: Any) -> dict[int, bool]:
    """片单里所有影片：TMDB 编号 → 是否已入馆（同一部在多个片单里，有一处入馆就算入馆）。"""
    return {
        int(row["tmdb_id"]): bool(row["owned"]) for row in conn.execute(
            "SELECT tmdb_id,MAX(library_state='in_library') AS owned FROM playlist_items WHERE tmdb_id IS NOT NULL GROUP BY tmdb_id",
        ).fetchall()
    }


def part_state(tmdb_id: int, release_date: str, index: dict[int, bool], ignored: set[int]) -> str:
    """owned 已入馆 / listed 在片单里但还没入馆 / ignored 已忽略 / unreleased 还没上映 / missing 缺。"""
    if tmdb_id in index:
        return "owned" if index[tmdb_id] else "listed"
    if tmdb_id in ignored:
        return "ignored"
    if not release_date or release_date > date.today().isoformat():
        return "unreleased"
    return "missing"


def _ignored(conn: Any) -> set[int]:
    return {int(row[0]) for row in conn.execute("SELECT tmdb_id FROM completion_ignored").fetchall()}


def _year(release_date: str) -> int | None:
    return to_int(release_date[:4]) if release_date[:4].isdigit() else None


def collections_view(conn: Any) -> dict[str, Any]:
    """有影片入馆、且系列里还缺已上映影片的系列；以及系列信息的扫描进度。"""
    index, ignored = library_index(conn), _ignored(conn)
    total = to_int(conn.execute("SELECT COUNT(DISTINCT tmdb_id) FROM playlist_items WHERE tmdb_id IS NOT NULL").fetchone()[0])
    known = to_int(conn.execute("SELECT COUNT(DISTINCT tmdb_id) FROM playlist_items WHERE tmdb_id IS NOT NULL AND collection_id IS NOT NULL").fetchone()[0])
    collections = []
    for row in conn.execute("SELECT id,name,parts_json FROM tmdb_collections ORDER BY name").fetchall():
        parts = []
        for part in json.loads(row["parts_json"] or "[]"):
            state = part_state(int(part["id"]), str(part.get("release_date") or ""), index, ignored)
            parts.append({"tmdb_id": int(part["id"]), "title": part["title"], "year": _year(str(part.get("release_date") or "")), "state": state})
        parts.sort(key=lambda part: (part["year"] or 9999, part["title"]))
        owned = sum(1 for part in parts if part["state"] == "owned")
        missing = sum(1 for part in parts if part["state"] == "missing")
        if owned and missing:
            collections.append({"id": int(row["id"]), "name": row["name"], "owned": owned, "total": len(parts), "missing": missing, "parts": parts})
    collections.sort(key=lambda item: (-item["missing"], item["name"]))
    return {"scanned": known, "total": total, "collections": collections}


async def search_directors(query: str) -> list[dict[str, Any]]:
    people = await TMDBClient().search_person(query.strip())
    return [
        {
            "id": to_int(person["id"]), "name": person.get("name") or "",
            "known_for": [str(work.get("title") or work.get("name") or "") for work in (person.get("known_for") or [])[:3] if work.get("title") or work.get("name")],
        }
        for person in people if person.get("known_for_department") == "Directing"
    ][:6]


async def director_view(person_id: int, min_votes: int) -> dict[str, Any]:
    """导演的全部电影作品（只算署名“导演”的），按上映年份；票数太少的冷门片默认不列（已入馆 / 在片单里的照常列）。"""
    client = TMDBClient()
    person, credits = await asyncio.gather(client.person_details(person_id), client.person_movie_credits(person_id))
    with connect() as conn:
        index, ignored = library_index(conn), _ignored(conn)
    films: dict[int, dict[str, Any]] = {}
    for work in credits.get("crew") or []:
        if work.get("job") != "Director" or not work.get("id") or work.get("adult"):
            continue
        tmdb_id = to_int(work["id"])
        release_date = str(work.get("release_date") or "")
        state = part_state(tmdb_id, release_date, index, ignored)
        if state in {"missing", "ignored"} and to_int(work.get("vote_count") or 0) < min_votes:
            continue  # 冷门片（短片、未发行的作品等）
        films[tmdb_id] = {
            "tmdb_id": tmdb_id, "title": work.get("title") or work.get("original_title") or "", "year": _year(release_date),
            "state": state, "votes": to_int(work.get("vote_count") or 0),
        }
    ordered = sorted(films.values(), key=lambda film: (film["year"] or 9999, film["title"]))
    return {
        "id": person_id, "name": person.get("name") or "", "owned": sum(1 for film in ordered if film["state"] == "owned"),
        "total": len(ordered), "films": ordered,
    }


# ---------- 动作 ----------

def set_ignored(tmdb_id: int, ignored: bool) -> None:
    with connect() as conn:
        if ignored:
            conn.execute("INSERT OR REPLACE INTO completion_ignored(tmdb_id,ignored_at) VALUES(?,?)", (tmdb_id, utc_now()))
        else:
            conn.execute("DELETE FROM completion_ignored WHERE tmdb_id=?", (tmdb_id,))


def completion_playlist_id(conn: Any) -> int:
    """自动管理的“补全”片单；第一次用到时创建，放在所有片单最后。"""
    row = conn.execute("SELECT id FROM playlists WHERE source_type=?", (COMPLETION_SOURCE,)).fetchone()
    if row:
        return int(row["id"])
    position = to_int(conn.execute("SELECT COALESCE(MAX(position),0)+1 FROM playlists").fetchone()[0])
    return to_int(conn.execute(
        "INSERT INTO playlists(name,position,source_type,created_at) VALUES(?,?,?,?)",
        (COMPLETION_PLAYLIST_NAME, position, COMPLETION_SOURCE, utc_now()),
    ).lastrowid)


async def add_and_search(tmdb_ids: list[int]) -> dict[str, Any]:
    """把缺的影片加进“补全”片单并立即开始寻片；已在片单里的跳过。"""
    from .search import begin_search_task_slot, run_search  # 延迟导入：search 依赖面很大

    if not settings.tmdb_api_key:
        raise HTTPException(422, "请先在馆务中填写 TMDB API Key")
    unique = list(dict.fromkeys(tmdb_ids))[:MAX_ADD]
    with connect() as conn:
        index = library_index(conn)
        if not searchable_site_ids(conn):
            raise HTTPException(422, "请先在馆务中选择至少一个参与搜索的站点")
        begin_search_task_slot(conn)  # 名额已满就先拒绝，不必再读 TMDB
    todo = [tmdb_id for tmdb_id in unique if tmdb_id not in index]
    skipped = [{"tmdb_id": tmdb_id, "reason": "已在片单里" if index.get(tmdb_id) is not None else ""} for tmdb_id in unique if tmdb_id in index]
    client = TMDBClient()
    details: dict[int, dict[str, Any]] = {}
    for tmdb_id in todo:
        try:
            details[tmdb_id] = await client.movie_details(tmdb_id)
        except Exception as exc:
            skipped.append({"tmdb_id": tmdb_id, "reason": f"读取 TMDB 失败：{safe_error(exc)}"})
    if not details:
        raise HTTPException(422, "没有可以加入的影片")
    item_ids: list[int] = []
    # 占寻片名额、写入影片、建寻片任务在同一个事务里：名额已满时（429）整体回滚，不留下“已入片单却没寻片”的影片。
    with connect() as conn:
        begin_search_task_slot(conn)
        playlist_id = completion_playlist_id(conn)
        rank = to_int(conn.execute("SELECT COALESCE(MAX(rank_no),0) FROM playlist_items WHERE playlist_id=?", (playlist_id,)).fetchone()[0])
        for tmdb_id, data in details.items():
            rank += 1
            title = str(data.get("title") or "").strip()
            original = str(data.get("original_title") or title).strip() or f"TMDB {tmdb_id}"
            year = str(data.get("release_date") or "")[:4]
            item_ids.append(to_int(conn.execute(
                """INSERT INTO playlist_items(playlist_id,rank_no,imdb_id,original_title,year,chinese_title,tmdb_id,collection_id)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (playlist_id, rank, data.get("imdb_id") or None, original, to_int(year) if year.isdigit() else None,
                 title if has_han(title) else None, tmdb_id, _collection_id(data)),
            ).lastrowid))
        task_id = insert_search_task(
            conn, playlist_id, range_start=rank - len(item_ids) + 1, range_end=rank, trigger="completion",
            site_ids=searchable_site_ids(conn), item_ids=item_ids,
        )
    for item_id, (tmdb_id, data) in zip(item_ids, details.items()):
        persist_tmdb_item(item_id, data, data.get("imdb_id"))
    event_logger().info("completion_added", extra={"detail": f"补全：加入 {len(item_ids)} 部影片并开始寻片"})
    SEARCH.start(task_id, run_search(task_id))
    return {"added": len(item_ids), "task_id": task_id, "playlist_id": playlist_id, "skipped": skipped}
