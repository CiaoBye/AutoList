"""补全：已入馆影片所属的 TMDB 系列、导演的全部作品里，馆里还缺哪些。"""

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

COLLECTION_BATCH = 15
PARTS_BATCH = 10
PARTS_TTL = timedelta(days=7)
COMPLETION_SOURCE = "completion"
COMPLETION_PLAYLIST_NAME = "补全"
MAX_ADD = 30
FAILURE_BACKOFF_HOURS = (1, 6, 24)
_failures: dict[tuple[str, int], tuple[int, float]] = {}


def _collection_id(details: dict[str, Any]) -> int:
    return to_int((details.get("belongs_to_collection") or {}).get("id") or 0)


def _not_found(exc: Exception) -> bool:
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 404


def _due(kind: str, key: int, now: float) -> bool:
    return (entry := _failures.get((kind, key))) is None or now >= entry[1]


def _record_failure(kind: str, key: int, event: str, exc: Exception) -> None:
    count = _failures.get((kind, key), (0, 0.0))[0] + 1
    hours = FAILURE_BACKOFF_HOURS[min(count, len(FAILURE_BACKOFF_HOURS)) - 1]
    _failures[(kind, key)] = (count, time.monotonic() + hours * 3600)
    if count == 1:
        event_logger().warning(event, extra={f"{kind}_id": key, "error": safe_error(exc), "retry_hours": hours})


async def scan_collections() -> int:
    if not settings.tmdb_api_key:
        return 0
    now = time.monotonic()
    with connect() as conn:
        pending = [int(r[0]) for r in conn.execute("SELECT DISTINCT tmdb_id FROM playlist_items WHERE tmdb_id IS NOT NULL AND collection_id IS NULL").fetchall()]
    pending = [tid for tid in pending if _due("tmdb", tid, now)][:COLLECTION_BATCH]
    sem, client = asyncio.Semaphore(3), TMDBClient()

    async def read(tid: int) -> tuple[int, int | None]:
        async with sem:
            try:
                return tid, _collection_id(await client.movie_details(tid))
            except Exception as exc:
                if _not_found(exc):
                    return tid, 0
                _record_failure("tmdb", tid, "completion_collection_failed", exc)
                return tid, None

    done = 0
    for tid, cid in await asyncio.gather(*(read(tid) for tid in pending)):
        if cid is None:
            continue
        _failures.pop(("tmdb", tid), None)
        with connect() as conn:
            conn.execute("UPDATE playlist_items SET collection_id=? WHERE tmdb_id=?", (cid, tid))
        done += 1
    return done + await refresh_collection_parts()


async def refresh_collection_parts() -> int:
    cutoff, now = (datetime.now(timezone.utc) - PARTS_TTL).isoformat(), time.monotonic()
    with connect() as conn:
        stale = [int(r[0]) for r in conn.execute(
            "SELECT DISTINCT p.collection_id FROM playlist_items p LEFT JOIN tmdb_collections c ON c.id=p.collection_id WHERE p.collection_id>0 AND (c.id IS NULL OR c.fetched_at<?)",
            (cutoff,),
        ).fetchall()]
    client, refreshed = TMDBClient(), 0
    for cid in [c for c in stale if _due("collection", c, now)][:PARTS_BATCH]:
        try:
            data = await client.collection_details(cid)
        except Exception as exc:
            if _not_found(exc):
                event_logger().info("completion_collection_missing", extra={"collection_id": cid})
                with connect() as conn:
                    conn.execute("UPDATE playlist_items SET collection_id=0 WHERE collection_id=?", (cid,))
                    conn.execute("DELETE FROM tmdb_collections WHERE id=?", (cid,))
            else:
                _record_failure("collection", cid, "completion_parts_failed", exc)
            continue
        _failures.pop(("collection", cid), None)
        parts = [
            {"id": to_int(p.get("id")), "title": p.get("title") or p.get("original_title") or "", "original_title": p.get("original_title") or "",
             "release_date": p.get("release_date") or "", "vote_count": to_int(p.get("vote_count") or 0)}
            for p in (data.get("parts") or []) if p.get("id")
        ]
        with connect() as conn:
            conn.execute("INSERT OR REPLACE INTO tmdb_collections(id,name,parts_json,fetched_at) VALUES(?,?,?,?)", (cid, str(data.get("name") or ""), json.dumps(parts, ensure_ascii=False), utc_now()))
        refreshed += 1
    return refreshed


def library_index(conn: Any) -> dict[int, bool]:
    return {int(r["tmdb_id"]): bool(r["owned"]) for r in conn.execute("SELECT tmdb_id,MAX(library_state='in_library') AS owned FROM playlist_items WHERE tmdb_id IS NOT NULL GROUP BY tmdb_id").fetchall()}


def part_state(tmdb_id: int, release_date: str, index: dict[int, bool], ignored: set[int]) -> str:
    if tmdb_id in index:
        return "owned" if index[tmdb_id] else "listed"
    if tmdb_id in ignored:
        return "ignored"
    return "unreleased" if not release_date or release_date > date.today().isoformat() else "missing"


def _ignored(conn: Any) -> set[int]:
    return {int(r[0]) for r in conn.execute("SELECT tmdb_id FROM completion_ignored").fetchall()}


def _year(release_date: str) -> int | None:
    return to_int(release_date[:4]) if release_date[:4].isdigit() else None


def collections_view(conn: Any) -> dict[str, Any]:
    index, ignored = library_index(conn), _ignored(conn)
    total = to_int(conn.execute("SELECT COUNT(DISTINCT tmdb_id) FROM playlist_items WHERE tmdb_id IS NOT NULL").fetchone()[0])
    known = to_int(conn.execute("SELECT COUNT(DISTINCT tmdb_id) FROM playlist_items WHERE tmdb_id IS NOT NULL AND collection_id IS NOT NULL").fetchone()[0])
    collections = []
    for row in conn.execute("SELECT id,name,parts_json FROM tmdb_collections ORDER BY name").fetchall():
        parts = sorted([
            {"tmdb_id": int(p["id"]), "title": p["title"], "year": _year(str(p.get("release_date") or "")), "state": part_state(int(p["id"]), str(p.get("release_date") or ""), index, ignored)}
            for p in json.loads(row["parts_json"] or "[]")
        ], key=lambda p: (p["year"] or 9999, p["title"]))
        owned, missing = sum(p["state"] == "owned" for p in parts), sum(p["state"] == "missing" for p in parts)
        if owned and missing:
            collections.append({"id": int(row["id"]), "name": row["name"], "owned": owned, "total": len(parts), "missing": missing, "parts": parts})
    collections.sort(key=lambda c: (-c["missing"], c["name"]))
    return {"scanned": known, "total": total, "collections": collections}


async def search_directors(query: str) -> list[dict[str, Any]]:
    return [
        {"id": to_int(p["id"]), "name": p.get("name") or "", "known_for": [str(w.get("title") or w.get("name") or "") for w in (p.get("known_for") or [])[:3] if w.get("title") or w.get("name")]}
        for p in await TMDBClient().search_person(query.strip()) if p.get("known_for_department") == "Directing"
    ][:6]


async def director_view(person_id: int, min_votes: int) -> dict[str, Any]:
    client = TMDBClient()
    person, credits = await asyncio.gather(client.person_details(person_id), client.person_movie_credits(person_id))
    with connect() as conn:
        index, ignored = library_index(conn), _ignored(conn)
    films: dict[int, dict[str, Any]] = {}
    for w in credits.get("crew") or []:
        if w.get("job") != "Director" or not w.get("id") or w.get("adult"):
            continue
        tid, rd = to_int(w["id"]), str(w.get("release_date") or "")
        st = part_state(tid, rd, index, ignored)
        if st in {"missing", "ignored"} and to_int(w.get("vote_count") or 0) < min_votes:
            continue
        films[tid] = {"tmdb_id": tid, "title": w.get("title") or w.get("original_title") or "", "year": _year(rd), "state": st, "votes": to_int(w.get("vote_count") or 0)}
    ordered = sorted(films.values(), key=lambda f: (f["year"] or 9999, f["title"]))
    return {"id": person_id, "name": person.get("name") or "", "owned": sum(f["state"] == "owned" for f in ordered), "total": len(ordered), "films": ordered}


def set_ignored(tmdb_id: int, ignored: bool) -> None:
    with connect() as conn:
        if ignored:
            conn.execute("INSERT OR REPLACE INTO completion_ignored(tmdb_id,ignored_at) VALUES(?,?)", (tmdb_id, utc_now()))
        else:
            conn.execute("DELETE FROM completion_ignored WHERE tmdb_id=?", (tmdb_id,))


def completion_playlist_id(conn: Any) -> int:
    if row := conn.execute("SELECT id FROM playlists WHERE source_type=?", (COMPLETION_SOURCE,)).fetchone():
        return int(row["id"])
    pos = to_int(conn.execute("SELECT COALESCE(MAX(position),0)+1 FROM playlists").fetchone()[0])
    return to_int(conn.execute("INSERT INTO playlists(name,position,source_type,created_at) VALUES(?,?,?,?)", (COMPLETION_PLAYLIST_NAME, pos, COMPLETION_SOURCE, utc_now())).lastrowid)


async def add_and_search(tmdb_ids: list[int]) -> dict[str, Any]:
    from .search import begin_search_task_slot, run_search

    if not settings.tmdb_api_key:
        raise HTTPException(422, "请先在馆务中填写 TMDB API Key")
    unique = list(dict.fromkeys(tmdb_ids))[:MAX_ADD]
    with connect() as conn:
        index = library_index(conn)
        if not searchable_site_ids(conn):
            raise HTTPException(422, "请先在馆务中选择至少一个参与搜索的站点")
        begin_search_task_slot(conn)
    todo = [tid for tid in unique if tid not in index]
    skipped = [{"tmdb_id": tid, "reason": "已在片单里" if index.get(tid) is not None else ""} for tid in unique if tid in index]
    client, details = TMDBClient(), {}
    for tid in todo:
        try:
            details[tid] = await client.movie_details(tid)
        except Exception as exc:
            skipped.append({"tmdb_id": tid, "reason": f"读取 TMDB 失败：{safe_error(exc)}"})
    if not details:
        raise HTTPException(422, "没有可以加入的影片")
    item_ids: list[int] = []
    with connect() as conn:
        begin_search_task_slot(conn)
        playlist_id = completion_playlist_id(conn)
        rank = to_int(conn.execute("SELECT COALESCE(MAX(rank_no),0) FROM playlist_items WHERE playlist_id=?", (playlist_id,)).fetchone()[0])
        for tid, data in details.items():
            rank += 1
            title = str(data.get("title") or "").strip()
            original, year = str(data.get("original_title") or title).strip() or f"TMDB {tid}", str(data.get("release_date") or "")[:4]
            item_ids.append(to_int(conn.execute(
                "INSERT INTO playlist_items(playlist_id,rank_no,imdb_id,original_title,year,chinese_title,tmdb_id,collection_id) VALUES(?,?,?,?,?,?,?,?)",
                (playlist_id, rank, data.get("imdb_id") or None, original, to_int(year) if year.isdigit() else None, title if has_han(title) else None, tid, _collection_id(data)),
            ).lastrowid))
        task_id = insert_search_task(conn, playlist_id, range_start=rank - len(item_ids) + 1, range_end=rank, trigger="completion", site_ids=searchable_site_ids(conn), item_ids=item_ids)
    for item_id, (_, data) in zip(item_ids, details.items()):
        persist_tmdb_item(item_id, data, data.get("imdb_id"))
    event_logger().info("completion_added", extra={"detail": f"补全：加入 {len(item_ids)} 部影片并开始寻片"})
    SEARCH.start(task_id, run_search(task_id))
    return {"added": len(item_ids), "task_id": task_id, "playlist_id": playlist_id, "skipped": skipped}
