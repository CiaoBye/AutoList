"""挑选台：有候选、已选定与无合格资源的影片。"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from fastapi import APIRouter, HTTPException

from ..candidate_policy import parse_resolution
from ..clients import EmbyClient
from ..config import settings
from ..contexts import _key_id
from ..database import connect, db_read_version
from ..queries.films import playlist_items, playlist_summaries, submitted_downloads
from ..queries.search import active_search_progress
from ..queries.sites import site_display_rows
from ..responses import PickPage
from ..services.candidates import candidate_view, latest_candidate_rows, resolution_order
from ..services.films import project_films
from ..services.history import transfer_info
from ..services.identity import identity_flag
from ..services.search import resolution_height
from ..services.transmission_snapshot import _current_downloads_cached
from ..state import raw_candidates
from ..util import to_int

router = APIRouter()
PICK_BUCKETS = ("candidates", "selected", "upgrade", "no_eligible", "stalled")
_VIEWS_CACHE: dict[tuple[Any, ...], dict[int, dict[str, Any]]] = {}


def _build_views(conn: Any, chosen_ids: list[int]) -> dict[int, dict[str, Any]]:
    key = (db_read_version(conn), int(time.time() // 60), _key_id(), tuple(chosen_ids))
    if (cached := _VIEWS_CACHE.get(key)) is not None:
        return cached
    rows_by_item, site_rows = latest_candidate_rows(conn, chosen_ids), site_display_rows(conn)
    all_cids = [str(r["id"]) for rows in rows_by_item.values() for r in rows]
    avail = raw_candidates.available(all_cids, conn=conn) if all_cids else set()
    res_order, profiles = set(resolution_order()), {str(r["name"]).lower(): r for r in site_rows}
    views = {iid: candidate_view(rows_by_item.get(iid, []), site_rows, available_contexts=avail, res_order=res_order, _site_profiles=profiles) for iid in chosen_ids}
    if len(_VIEWS_CACHE) > 8:
        _VIEWS_CACHE.clear()
    _VIEWS_CACHE[key] = views
    return views


def _pick_bucket(film: dict[str, Any]) -> str | None:
    st, issues = film["status"], film["issues"]
    if st in {"candidates", "selected"}:
        return st
    if st == "downloading" and "download_stalled" in issues:
        return "stalled"
    if st == "missing" and "no_eligible" in issues:
        return "no_eligible"
    return "upgrade" if st == "in_library" and "upgrade_ready" in issues else None


async def _current_releases(films: list[dict[str, Any]]) -> dict[int, list[dict[str, Any]]]:
    current: dict[int, list[dict[str, Any]]] = {}
    upgrades, stalled = [f for f in films if f["bucket"] == "upgrade"], [f for f in films if f["bucket"] == "stalled"]
    if upgrades and settings.emby_base_url and settings.emby_api_key:
        async def versions(film: dict[str, Any]) -> tuple[int, list[dict[str, Any]]]:
            try:
                found = await EmbyClient().versions(film.get("tmdb_id"), film.get("imdb_id"))
            except Exception:
                found = []
            return film["id"], [{"kind": "library", "name": i["name"], "size": i["size"], "resolution": f"{i['tier']}p" if i.get("tier") else None} for i in found]

        current.update(await asyncio.gather(*(versions(f) for f in upgrades)))
    if stalled:
        try:
            torrents, _ = await _current_downloads_cached()
        except Exception:
            torrents = []
        by_hash = {str(t.get("hashString") or "").lower(): t for t in torrents}
        with connect() as conn:
            submitted = submitted_downloads(conn, [f["id"] for f in stalled])
        for film in stalled:
            releases = []
            for rec in submitted.get(film["id"], []):
                if torrent := by_hash.get(str(rec["submission_hash"]).lower()):
                    info = transfer_info(torrent)
                    releases.append({
                        "kind": "download", "name": str(torrent.get("name") or ""), "size": to_int(torrent.get("totalSize")) or None,
                        "site": rec["site_name"], "percent": info["percent"],
                        "idle_hours": round(info["idle_hours"]) if info["idle_hours"] is not None else None,
                    })
            current[film["id"]] = releases
    return current


def _original_height(releases: list[dict[str, Any]]) -> int | None:
    return max((h for r in releases if r["kind"] == "download" and (h := resolution_height(parse_resolution(str(r["name"]).upper())))), default=None)


@router.get("/api/picks", response_model=PickPage)
async def picks(playlist_id: int | None = None, status: str = "all") -> dict[str, Any]:
    if status != "all" and status not in PICK_BUCKETS:
        raise HTTPException(422, "不支持的挑选筛选")
    with connect() as conn:
        playlists = playlist_summaries(conn)
        if playlist_id is not None and not any(p["id"] == playlist_id for p in playlists):
            raise HTTPException(404, "片单不存在")
        items, searching = playlist_items(conn, playlist_id), active_search_progress(conn, playlist_id)
    pickable = [f for f in await project_films(items) if _pick_bucket(f)]
    actionable = [f for f in pickable if _pick_bucket(f) != "no_eligible"]
    counts = {"all": len(actionable), **{b: sum(_pick_bucket(f) == b for f in pickable) for b in PICK_BUCKETS}}
    chosen = actionable if status == "all" else [f for f in pickable if _pick_bucket(f) == status]
    next_search, flags = {i["id"]: i.get("next_search_at") for i in items}, {i["id"]: identity_flag(i) for i in items}
    with connect() as conn:
        views = dict(_build_views(conn, [f["id"] for f in chosen]))
    for film in chosen:
        film["bucket"] = _pick_bucket(film)
    current = await _current_releases(chosen)
    for film in chosen:
        if film["bucket"] == "stalled" and (floor := _original_height(current.get(film["id"], []))):
            views[film["id"]] = {**views[film["id"]], "candidates": [c for c in views[film["id"]]["candidates"] if (resolution_height(c.get("resolution")) or floor) >= floor]}
    return {
        "items": [{**f, "bucket": f["bucket"], "current": current.get(f["id"], []), "next_search_at": next_search.get(f["id"]), "identity_flag": flags.get(f["id"]), **views[f["id"]]} for f in chosen],
        "counts": counts, "playlists": playlists, "searching": searching,
    }
