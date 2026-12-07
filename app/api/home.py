"""藏馆首页：馆藏进度、待办、进行中的任务与海报架。"""

from __future__ import annotations

import random
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException

from ..config import settings
from ..database import connect
from ..queries.films import film_item, library_overview, playlist_items, playlist_summaries
from ..queries.sites import auto_paused_site_names, searchable_site_names
from ..responses import Film, HomeData, LibraryOverview
from ..services import sync
from ..services.films import project_films, status_counts
from ..services.library import hydrate_recent_emby_posters
from ..tasks import active_tasks
from ..util import to_int

router = APIRouter()
HOME_SHELF_SIZE = 24


@router.get("/api/home", response_model=HomeData)
async def home(playlist_id: int | None = None) -> dict[str, Any]:
    with connect() as conn:
        playlists = playlist_summaries(conn)
        if playlist_id is None and playlists:
            playlist_id = to_int(playlists[0]["id"])
        if playlist_id is not None and not any(p["id"] == playlist_id for p in playlists):
            raise HTTPException(404, "片单不存在")
        items = playlist_items(conn, playlist_id) if playlist_id is not None else []
        failing, empty, paused, tasks = searchable_site_names(conn, "error"), searchable_site_names(conn, "empty"), auto_paused_site_names(conn), active_tasks(conn)
    sync.kick()
    in_lib = [i for i in items if i.get("library_state") == "in_library"]
    if settings.dashboard_random_posters:
        seed = to_int(datetime.now(timezone.utc).strftime("%Y%m%d"))
        recent_items = sorted(in_lib, key=lambda i: (to_int(i["id"]) * 1103515245 + seed) & 0x7FFFFFFF)[:HOME_SHELF_SIZE]
    else:
        recent_items = sorted(in_lib, key=lambda i: str(i.get("library_checked_at") or ""), reverse=True)[:HOME_SHELF_SIZE]
    await hydrate_recent_emby_posters(recent_items)
    projected = await project_films(items)
    counts, by_id = status_counts(projected), {f["id"]: f for f in projected}
    searchable = [f for f in projected if f["status"] == "missing" and "no_eligible" not in f["issues"]]
    specs: tuple[tuple[str, int, dict[str, Any]], ...] = (
        ("search_missing", len(searchable), {}), ("pick", counts["candidates"], {}), ("submit", counts["selected"], {}),
        ("unrecognized", counts["unrecognized"], {}), ("unchecked", counts["unchecked"], {"emby_configured": bool(settings.emby_base_url and settings.emby_api_key)}),
        ("no_eligible", counts["issue:no_eligible"], {}), ("submit_failed", counts["issue:submit_failed"], {}),
        ("context_expired", counts["issue:context_expired"], {}), ("download_stalled", counts["issue:download_stalled"], {}),
        ("organize_failed", counts["issue:organize_failed"], {}), ("failing_sites", len(failing), {"names": failing[:5]}),
        ("empty_sites", len(empty), {"names": empty[:5]}), ("paused_sites", len(paused), {"names": paused[:5]}),
    )
    return {
        "playlists": playlists, "playlist_id": playlist_id, "counts": counts,
        "todos": [{"key": k, "count": n, **extra} for k, n, extra in specs if n], "tasks": tasks,
        "recent": [by_id[iid] for i in recent_items if (iid := to_int(i["id"])) in by_id], "up_next": searchable[:HOME_SHELF_SIZE],
    }


@router.get("/api/tonight", response_model=list[Film])
async def tonight(playlist_id: int | None = None, n: int = 4) -> list[dict[str, Any]]:
    with connect() as conn:
        sql = "SELECT id FROM playlist_items WHERE library_state='in_library' AND watched=0" + (" AND playlist_id=?" if playlist_id is not None else "")
        rows = conn.execute(sql, (playlist_id,) if playlist_id is not None else ()).fetchall()
        ids = random.sample([int(r["id"]) for r in rows], min(max(1, min(n, 12)), len(rows)))
        items = [i for iid in ids if (i := film_item(conn, iid))]
    return await project_films(items)


@router.get("/api/library/overview", response_model=LibraryOverview)
async def overview(playlist_id: int | None = None) -> dict[str, Any]:
    with connect() as conn:
        return library_overview(conn, playlist_id)
