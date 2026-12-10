"""Film-centred projection of playlists, searches, the pick list and downloads."""
from __future__ import annotations
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable
from ..config import settings
from ..database import connect, db_read_version
from ..domain.titles import TitleIndex, canonical_item_year, normalized_download_name
from ..queries import downloads as download_queries
from ..queries import upgrades as upgrade_queries
from ..security import signed_media_url
from ..state import forget_raw_candidate, raw_candidates
from ..util import looks_like_series, to_int, utc_now
from .history import _active_history_matches, _unfinished, long_stalled, organize_failures, transfer_info
from .search import _current_downloads_cached
HASH_PATTERN = re.compile(r"[0-9a-f]{40}")
FILM_STATUSES: tuple[str, ...] = ("unrecognized", "unchecked", "missing", "searching", "candidates", "selected", "downloading", "in_library")
FILM_STATUS_LABELS = {
    "unrecognized": "待识别", "unchecked": "待核对", "missing": "缺片", "searching": "寻片中",
    "candidates": "有候选", "selected": "已选定", "downloading": "下载中", "in_library": "已入馆",
}
FILM_ISSUE_LABELS = {
    "no_eligible": "等待资源", "submit_failed": "提交失败", "context_expired": "候选已过期", "organize_failed": "整理失败",
    "download_stalled": "下载停滞", "upgradable": "可升级", "upgrade_ready": "有升级候选", "duplicate": "重复版本",
}
UPGRADE_TARGET_TIER = 2160
QUALITY_TIERS = (2160, 1080, 720, 480)
EXTERNAL_FINISHED_DAYS = 7
FANART_PENDING_VERSION = "pending"
CANDIDATE_RETENTION_DAYS = 7
_NAME_MATCH_FIELDS = ("original_title", "chinese_title", "tmdb_title", "tmdb_original_title", "year", "tmdb_year", "tmdb_alt_titles_json")
_NAME_MATCH_LIMIT = 200_000
_name_matches: dict[tuple[str, int, int], bool] = {}
_SIGNALS_CACHE: dict[tuple[Any, ...], _Signals] = {}
@dataclass
class _Signals:
    active_search: set[int] = field(default_factory=set)
    searched: set[int] = field(default_factory=set)
    upgrade_ready: set[int] = field(default_factory=set)
    upgrade_recent: set[int] = field(default_factory=set)
    eligible: dict[int, list[str]] = field(default_factory=dict)
    selected: dict[int, list[str]] = field(default_factory=dict)
    submitted: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    last_submit_failed: set[int] = field(default_factory=set)
    downloading_active: set[int] = field(default_factory=set)
    transfer_states: dict[int, str] = field(default_factory=dict)
    stalled_long: set[int] = field(default_factory=set)
    healthy: set[int] = field(default_factory=set)
    active: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    newest_healthy: dict[int, int] = field(default_factory=dict)
    organize_failed: set[int] = field(default_factory=set)
    external: set[int] = field(default_factory=set)
    transmission_state: str = "unknown"
    contexts: set[str] = field(default_factory=set)
def _note_active(signals: _Signals, item_id: int, torrent: dict[str, Any]) -> None:
    signals.downloading_active.add(item_id)
    signals.active.setdefault(item_id, []).append(torrent)
    st = transfer_info(torrent)["state"]
    if long_stalled(torrent):
        if item_id not in signals.healthy:
            signals.stalled_long.add(item_id)
            signals.transfer_states[item_id] = st
        return
    if st == "downloading":
        signals.healthy.add(item_id)
        signals.newest_healthy[item_id] = max(signals.newest_healthy.get(item_id, 0), to_int(torrent.get("addedDate")))
        signals.stalled_long.discard(item_id)
        signals.transfer_states[item_id] = st
    elif item_id not in signals.healthy and item_id not in signals.stalled_long:
        signals.transfer_states[item_id] = st
def _placeholders(values: Iterable[Any]) -> str:
    return ",".join("?" for _ in values)
def _snapshot_item_ids(raw: Any) -> list[int] | None:
    if raw is None:
        return None
    try:
        values = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return [to_int(v) for v in values if str(v).isdigit()] if isinstance(values, list) else None
def _active_search_items(conn: Any, item_ids: set[int]) -> set[int]:
    active: set[int] = set()
    for task in conn.execute("SELECT playlist_id,range_start,range_end,item_ids_json,done_item_ids_json FROM search_tasks WHERE status IN ('queued','running')").fetchall():
        done = set(_snapshot_item_ids(task["done_item_ids_json"]) or [])
        snapshot = _snapshot_item_ids(task["item_ids_json"])
        if snapshot is not None:
            active.update(iid for iid in snapshot if iid in item_ids and iid not in done)
            continue
        for row in conn.execute("SELECT id FROM playlist_items WHERE playlist_id=? AND rank_no BETWEEN ? AND ?", (task["playlist_id"], task["range_start"], task["range_end"])).fetchall():
            if (iid := to_int(row["id"])) in item_ids and iid not in done:
                active.add(iid)
    return active
def current_candidate_tasks(conn: Any, item_ids: Iterable[int]) -> dict[int, list[int]]:
    ids = sorted({to_int(i) for i in item_ids})
    if not ids:
        return {}
    latest = conn.execute(f"SELECT playlist_item_id, MAX(task_id) AS task_id FROM candidates WHERE playlist_item_id IN ({_placeholders(ids)}) GROUP BY playlist_item_id", ids).fetchall()  # nosec B608
    if not latest:
        return {}
    retry_parents = {int(r[0]): int(r[1]) for r in conn.execute("SELECT id, parent_task_id FROM search_tasks WHERE trigger='retry' AND parent_task_id IS NOT NULL").fetchall()}
    chains: dict[int, list[int]] = {}
    for row in latest:
        chain, tid = [], int(row[1])
        while tid and tid not in chain:
            chain.append(tid)
            tid = retry_parents.get(tid)
        chains[int(row[0])] = chain
    return chains
def _clone_signals(s: _Signals) -> _Signals:
    return _Signals(
        active_search=s.active_search, searched=s.searched, upgrade_ready=s.upgrade_ready, upgrade_recent=s.upgrade_recent,
        eligible=s.eligible, selected=s.selected, submitted=s.submitted, last_submit_failed=s.last_submit_failed, contexts=s.contexts,
    )
def _collect_signals(conn: Any, items: list[dict[str, Any]]) -> _Signals:
    signals = _Signals()
    item_ids = {to_int(item["id"]) for item in items}
    if not item_ids:
        return signals
    ids = sorted(item_ids)
    from ..contexts import _key_id
    cache_key = (db_read_version(conn), int(time.time() // 60), _key_id(), tuple(ids))
    if (cached := _SIGNALS_CACHE.get(cache_key)) is not None:
        return _clone_signals(cached)
    marks, meta, last_attempt = _placeholders(ids), {to_int(i["id"]): i for i in items}, {}
    signals.active_search = _active_search_items(conn, item_ids)
    for row in conn.execute(f"SELECT playlist_item_id, MAX(finished_at) FROM search_attempts WHERE playlist_item_id IN ({marks}) GROUP BY playlist_item_id", ids).fetchall():  # nosec B608
        iid, finished = int(row[0]), str(row[1] or "")
        last_attempt[iid] = finished
        if not ((cleared := meta[iid].get("candidates_cleared_at")) and finished <= str(cleared)):
            signals.searched.add(iid)
    if chains := current_candidate_tasks(conn, ids):
        all_tids, c_iids = sorted({tid for tl in chains.values() for tid in tl}), list(chains)
        chain_sets = {iid: set(tl) for iid, tl in chains.items()}
        for iid in chains:
            signals.eligible[iid] = []
        for row in conn.execute(
            f"SELECT playlist_item_id, task_id, id FROM candidates WHERE playlist_item_id IN ({_placeholders(c_iids)}) AND task_id IN ({_placeholders(all_tids)}) AND eligibility='eligible'",  # nosec B608
            (*c_iids, *all_tids),
        ).fetchall():
            if int(row[1]) in chain_sets[int(row[0])]:
                signals.eligible[int(row[0])].append(str(row[2]))
    for row in conn.execute(f"SELECT c.playlist_item_id, c.id FROM selection_items sel JOIN candidates c ON c.id=sel.candidate_id WHERE c.playlist_item_id IN ({marks})", ids).fetchall():  # nosec B608
        signals.selected.setdefault(int(row[0]), []).append(str(row[1]))
    history_rows = conn.execute(
        f"SELECT h.id, h.success, h.submission_hash, h.torrent_name, h.created_at, h.playlist_item_id AS item_id FROM download_history h WHERE h.playlist_item_id IN ({marks}) "  # nosec B608
        f"UNION ALL SELECT h.id, h.success, h.submission_hash, h.torrent_name, h.created_at, c.playlist_item_id AS item_id "
        f"FROM download_history h JOIN candidates c ON c.id=h.candidate_id WHERE h.playlist_item_id IS NULL AND c.playlist_item_id IN ({marks}) ORDER BY id",
        (*ids, *ids),
    ).fetchall()
    latest_ok, failed_at = {}, {}
    for row in history_rows:
        iid = int(row["item_id"])
        latest_ok[iid] = bool(row["success"])
        if row["success"]:
            signals.submitted.setdefault(iid, []).append(dict(row))
        else:
            failed_at[iid] = (int(row["id"]), str(row["created_at"] or ""))
    signals.last_submit_failed = {
        iid for iid, ok in latest_ok.items()
        if not ok and failed_at[iid][0] > to_int(meta[iid].get("failure_dismissed_id") if iid in meta else 0) and not (last_attempt.get(iid, "") > failed_at[iid][1])
    }
    signals.upgrade_ready = upgrade_queries.ready_item_ids(conn, ids)
    signals.upgrade_recent = upgrade_queries.recently_searched_ids(conn)
    cand_ids = sorted({cid for cids in (*signals.eligible.values(), *signals.selected.values()) for cid in cids})
    signals.contexts = raw_candidates.available(cand_ids, conn=conn) if cand_ids else set()
    if len(_SIGNALS_CACHE) > 16:
        _SIGNALS_CACHE.clear()
    _SIGNALS_CACHE[cache_key] = signals
    return _clone_signals(signals)
def _torrent_hash(torrent: dict[str, Any]) -> str:
    return str(torrent.get("hashString") or "").strip().casefold()
async def _attach_transmission(signals: _Signals, items_by_id: dict[int, dict[str, Any]], live: list[dict[str, Any]] | None = None) -> None:
    torrents, tx_state = (live, "known_present" if live else "known_empty") if live is not None else await _current_downloads_cached()
    signals.transmission_state = tx_state
    if tx_state == "unknown":
        return
    failures = await organize_failures() if signals.submitted else {}
    histories = [{**row, "_playlist_item": items_by_id.get(iid)} for iid, rows in signals.submitted.items() for row in rows]
    matched, _ = _active_history_matches(histories, torrents)
    for row in histories:
        hid, iid = to_int(row["id"]), to_int(row["item_id"])
        if hid in matched:
            _note_active(signals, iid, matched[hid])
        elif str(row.get("submission_hash") or "").strip().casefold() in failures:
            signals.organize_failed.add(iid)
    known_hashes = {str(r.get("submission_hash") or "").strip().casefold() for r in histories}
    await _attach_external(signals, items_by_id, torrents, known_hashes, failures)
def _item_signature(item: dict[str, Any]) -> int:
    return hash(tuple(str(item.get(f) or "") for f in _NAME_MATCH_FIELDS))
def _match_key(name: str, item: dict[str, Any]) -> tuple[str, int, int]:
    return (name, to_int(item["id"]), _item_signature(item))
def _external_matches(torrent: dict[str, Any], entry: dict[str, Any] | None, title_index: TitleIndex, by_tmdb: dict[int, list[int]]) -> list[int]:
    name = str(torrent.get("name") or "")
    if (entry and entry.get("media_type") == "tv") or looks_like_series(name):
        return []
    if entry and entry.get("tmdb_id"):
        return by_tmdb.get(to_int(entry["tmdb_id"]), []) if entry.get("media_type") == "movie" else []
    found = title_index.match_strict(name)
    return [to_int(i["id"]) for i in found] if len({to_int(i.get("tmdb_id")) or to_int(i["id"]) for i in found}) == 1 else []
async def _attach_external(
    signals: _Signals, items_by_id: dict[int, dict[str, Any]], torrents: list[dict[str, Any]], known_hashes: set[str], failures: dict[str, str],
) -> None:
    items = [i for i in items_by_id.values() if i.get("library_state") != "in_library"]
    unknown = [t for t in torrents if (h := _torrent_hash(t)) and h not in known_hashes]
    if not items or not unknown:
        return
    by_tmdb: dict[int, list[int]] = {}
    for item in items:
        if item.get("tmdb_id"):
            by_tmdb.setdefault(to_int(item["tmdb_id"]), []).append(to_int(item["id"]))
    with connect() as conn:
        media = download_queries.torrent_media(conn, [_torrent_hash(t) for t in unknown])
    cutoff, best, running, title_index = time.time() - EXTERNAL_FINISHED_DAYS * 86400, {}, {}, None
    for torrent in unknown:
        if not _unfinished(torrent) and to_int(torrent.get("addedDate")) < cutoff:
            continue
        entry = media.get(_torrent_hash(torrent))
        if (not entry or not entry.get("tmdb_id")) and title_index is None:
            title_index = TitleIndex(items)
        matched_ids = _external_matches(torrent, entry, title_index, by_tmdb) if title_index is not None else (
            [] if (entry and entry.get("media_type") == "tv" or looks_like_series(torrent.get("name")))
            else (by_tmdb.get(to_int(entry["tmdb_id"]), []) if (entry and entry.get("media_type") == "movie") else [])
        )
        for iid in matched_ids:
            if _unfinished(torrent):
                running.setdefault(iid, []).append(torrent)
            cur = best.get(iid)
            if cur is None or (_unfinished(torrent), to_int(torrent.get("addedDate"))) > (_unfinished(cur), to_int(cur.get("addedDate"))):
                best[iid] = torrent
    if not failures and any(not _unfinished(t) for t in best.values()):
        failures = await organize_failures()
    for iid, torrent in best.items():
        signals.external.add(iid)
        if iid in running:
            for active in running[iid]:
                _note_active(signals, iid, active)
        elif _torrent_hash(torrent) in failures:
            signals.organize_failed.add(iid)
def _resolve(item: dict[str, Any], signals: _Signals) -> tuple[str, list[str], str | None]:
    item_id, issues = to_int(item["id"]), []
    if item_id in signals.last_submit_failed:
        issues.append("submit_failed")
    lib_state = str(item.get("library_state") or "unknown")
    if lib_state == "in_library":
        item_tier = to_int(item.get("library_tier") or 0)
        marks = ["duplicate"] if to_int(item.get("library_copies") or 0) > 1 else []
        if settings.upgrade_enabled:
            if item_id in signals.upgrade_ready:
                marks.append("upgrade_ready")
            elif 0 < item_tier < UPGRADE_TARGET_TIER and item_id not in signals.upgrade_recent:
                marks.append("upgradable")
        return "in_library", marks, None
    if item_id in signals.submitted or item_id in signals.external:
        if item_id in signals.external:
            issues = [i for i in issues if i != "submit_failed"]
        if item_id in signals.downloading_active:
            st = signals.transfer_states.get(item_id, "downloading")
            transfer = st if st in {"stalled", "paused", "error"} else "active"
            if item_id in signals.stalled_long:
                issues.append("download_stalled")
        elif signals.transmission_state == "unknown":
            transfer = "unknown"
        else:
            transfer = "waiting_library"
            if item_id in signals.organize_failed:
                issues.append("organize_failed")
        return "downloading", issues, transfer
    if selected := signals.selected.get(item_id):
        if not any(cid in signals.contexts for cid in selected):
            issues.append("context_expired")
        return "selected", issues, None
    if item_id in signals.active_search:
        return "searching", issues, None
    if eligible := signals.eligible.get(item_id):
        if not any(cid in signals.contexts for cid in eligible):
            issues.append("context_expired")
        return "candidates", issues, None
    if item_id in signals.searched:
        issues.append("no_eligible")
    if item.get("tmdb_id") is None:
        return "unrecognized", issues, None
    return ("unchecked" if lib_state == "unknown" else "missing"), issues, None
def fanart_version(poster: str | None) -> str:
    return hashlib.sha1(poster.encode("utf-8")).hexdigest()[:10] if poster else FANART_PENDING_VERSION
def backdrop_url(item: dict[str, Any]) -> str | None:
    if not item.get("tmdb_id") or not (settings.fanart_api_key or settings.tmdb_api_key):
        return None
    fanart, tmdb = item.get("fanart_backdrop_url"), item.get("tmdb_backdrop_path")
    return None if fanart == "" and tmdb == "" else signed_media_url(f"/api/playlist-items/{item['id']}/backdrop?v={fanart_version(fanart or tmdb or None)}")
def _sign_media(path: str, has_token: bool) -> str:
    return signed_media_url(path) if has_token else path
def poster_url(item: dict[str, Any], *, _env: tuple[bool, bool, bool] | None = None) -> str | None:
    has_fanart, has_tmdb, has_token = _env if _env is not None else (bool(settings.fanart_api_key), bool(settings.tmdb_api_key), True)
    sign = (lambda p: _sign_media(p, has_token)) if _env is not None else signed_media_url
    iid, fanart = item["id"], item.get("fanart_poster_url")
    if has_fanart and item.get("tmdb_id") and fanart != "":
        return sign(f"/api/playlist-items/{iid}/fanart-poster?v={fanart_version(fanart)}")
    if item.get("emby_item_id") and item.get("emby_image_tag"):
        return sign(f"/api/playlist-items/{iid}/poster?tag={item['emby_image_tag']}")
    if has_tmdb and item.get("tmdb_id") and item.get("tmdb_poster_path") != "":
        return sign(f"/api/playlist-items/{iid}/tmdb-poster")
    return None
def film_summary(item: dict[str, Any], status: str, issues: list[str], transfer: str | None, *, _env: tuple[bool, bool, bool] | None = None) -> dict[str, Any]:
    iid = item["id"] if type(item["id"]) is int else to_int(item["id"])
    pid = item["playlist_id"] if type(item["playlist_id"]) is int else to_int(item["playlist_id"])
    watched = item.get("watched")
    return {
        "id": iid, "playlist_id": pid, "rank_no": item.get("rank_no"),
        "title": item["tmdb_title"] or item["chinese_title"] or item["original_title"],
        "original_title": item["tmdb_original_title"] or item["original_title"],
        "year": canonical_item_year(item), "tmdb_id": item.get("tmdb_id"), "imdb_id": item.get("tmdb_imdb_id") or item.get("imdb_id"),
        "library_state": item.get("library_state"), "library_tier": item.get("library_tier"), "watched": None if watched is None else bool(watched),
        "status": status, "status_label": FILM_STATUS_LABELS[status], "issues": issues,
        "issue_labels": [FILM_ISSUE_LABELS[i] for i in issues] if issues else [], "transfer": transfer, "poster_url": poster_url(item, _env=_env),
    }
async def project_films(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not items:
        return []
    with connect() as conn:
        signals = _collect_signals(conn, items)
    await _attach_transmission(signals, {to_int(i["id"]): i for i in items})
    env = (bool(settings.fanart_api_key), bool(settings.tmdb_api_key), bool(os.getenv("AUTOLIST_ACCESS_TOKEN", "").strip()))
    return [film_summary(item, *_resolve(item, signals), _env=env) for item in items]
def items_with_usable_candidates(items: list[dict[str, Any]]) -> set[int]:
    if not items:
        return set()
    with connect() as conn:
        signals = _collect_signals(conn, items)
    return {iid for iid, cids in signals.eligible.items() if any(cid in signals.contexts for cid in cids)}
async def replaced_stalled_torrents(items: list[dict[str, Any]], live: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    with connect() as conn:
        signals = _collect_signals(conn, items)
    await _attach_transmission(signals, {to_int(i["id"]): i for i in items}, live)
    replaced: dict[str, dict[str, Any]] = {}
    for iid, torrents in signals.active.items():
        if not (newest := signals.newest_healthy.get(iid)):
            continue
        candidates = [
            t for t in torrents
            if long_stalled(t) and to_int(t.get("addedDate")) < newest and HASH_PATTERN.fullmatch(_torrent_hash(t))
        ]
        if not candidates:
            continue
        removing_hashes = {_torrent_hash(t) for t in candidates}
        kept_names = {normalized_download_name(t.get("name")) for t in torrents if _torrent_hash(t) not in removing_hashes}
        for t in candidates:
            h = _torrent_hash(t)
            replaced[h] = {"item_id": iid, "hash": h, "name": str(t.get("name") or ""), "keep_data": normalized_download_name(t.get("name")) in kept_names}
    return list(replaced.values())
def status_counts(films: list[dict[str, Any]]) -> dict[str, int]:
    counts = {**{s: 0 for s in FILM_STATUSES}, "all": len(films), **{f"issue:{i}": 0 for i in FILM_ISSUE_LABELS}, **{f"tier:{t}": 0 for t in QUALITY_TIERS}, "tier:unknown": 0, "watch:watched": 0, "watch:unwatched": 0}
    valid_tiers = set(QUALITY_TIERS)
    for film in films:
        st = film["status"]
        counts[st] += 1
        for issue in film["issues"]:
            if (k := f"issue:{issue}") in counts:
                counts[k] += 1
        if st == "in_library":
            tier = film.get("library_tier")
            counts[f"tier:{tier}" if tier in valid_tiers else "tier:unknown"] += 1
        if (w := film.get("watched")) is True:
            counts["watch:watched"] += 1
        elif w is False:
            counts["watch:unwatched"] += 1
    return counts
def matches_query(film: dict[str, Any], query: str) -> bool:
    needle = query.strip().casefold()
    return not needle or any(v is not None and needle in str(v).casefold() for v in (film["title"], film["original_title"], film["imdb_id"], film["year"], film["rank_no"]))
def reidentify_item(item_id: int, media: dict[str, Any], fallback_imdb: str | None = None) -> None:
    from .recognition import tmdb_item_values, tmdb_original_language, tmdb_overview, tmdb_poster_path
    values = tmdb_item_values(media, fallback_imdb)
    with connect() as conn:
        old = conn.execute("SELECT tmdb_id FROM playlist_items WHERE id=?", (item_id,)).fetchone()
        changed = bool(old and to_int(old["tmdb_id"]) != to_int(values[0]))
        conn.execute(
            "UPDATE playlist_items SET tmdb_id=?,tmdb_title=?,tmdb_original_title=?,tmdb_year=?,tmdb_imdb_id=?,tmdb_checked_at=?,"
            "tmdb_poster_path=?,tmdb_original_language=?,fanart_poster_url=NULL,fanart_backdrop_url=NULL,tmdb_backdrop_path=NULL,"
            "tmdb_overview=COALESCE(?, CASE WHEN tmdb_id IS ? THEN tmdb_overview ELSE NULL END),"
            "tmdb_alt_titles_json=CASE WHEN tmdb_id IS ? THEN tmdb_alt_titles_json ELSE NULL END,"
            "tmdb_title_zh_checked_at=CASE WHEN tmdb_id IS ? THEN tmdb_title_zh_checked_at ELSE NULL END,"
            "emby_item_id=NULL,emby_image_tag=NULL,library_state='unknown',library_checked_at=NULL WHERE id=?",
            (*values, tmdb_poster_path(media), tmdb_original_language(media), tmdb_overview(media), values[0], values[0], values[0], item_id),
        )
        stale: list[str] = []
        if changed:
            stale = [r["id"] for r in conn.execute("SELECT id FROM candidates WHERE playlist_item_id=?", (item_id,)).fetchall()]
            conn.execute("DELETE FROM candidates WHERE playlist_item_id=?", (item_id,))
    for cid in stale:
        forget_raw_candidate(cid)
def clear_candidates(item_id: int) -> int:
    with connect() as conn:
        stale = [r["id"] for r in conn.execute(
            "SELECT id FROM candidates WHERE playlist_item_id=? AND id NOT IN (SELECT candidate_id FROM selection_items) AND submitted_at IS NULL",
            (item_id,),
        ).fetchall()]
        conn.executemany("DELETE FROM candidates WHERE id=?", [(cid,) for cid in stale])
        conn.execute("UPDATE playlist_items SET candidates_cleared_at=?, wait_streak=0, next_search_at=NULL WHERE id=?", (utc_now(), item_id))
    for cid in stale:
        forget_raw_candidate(cid)
    return len(stale)
def dismiss_submit_failure(item_id: int) -> None:
    with connect() as conn:
        latest = conn.execute(
            "SELECT MAX(h.id) FROM download_history h LEFT JOIN candidates c ON c.id=h.candidate_id WHERE COALESCE(h.playlist_item_id, c.playlist_item_id)=?",
            (item_id,),
        ).fetchone()[0]
        conn.execute("UPDATE playlist_items SET failure_dismissed_id=? WHERE id=?", (to_int(latest), item_id))
def clear_stale_candidates() -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=CANDIDATE_RETENTION_DAYS)).isoformat()
    with connect() as conn:
        due = [to_int(r["playlist_item_id"]) for r in conn.execute(
            "SELECT c.playlist_item_id FROM candidates c JOIN playlist_items p ON p.id=c.playlist_item_id "
            "WHERE c.eligibility='eligible' AND c.submitted_at IS NULL "
            "AND c.playlist_item_id NOT IN (SELECT c2.playlist_item_id FROM selection_items s JOIN candidates c2 ON c2.id=s.candidate_id) "
            "GROUP BY c.playlist_item_id HAVING MAX(c.created_at) < ?",
            (cutoff,),
        ).fetchall()]
    for iid in due:
        clear_candidates(iid)
    return len(due)
def store_library_state(item_id: int, state: str, emby_item_id: str | None, image_tag: str | None) -> None:
    with connect() as conn:
        conn.execute("UPDATE playlist_items SET library_state=?,library_checked_at=?,emby_item_id=?,emby_image_tag=? WHERE id=?", (state, utc_now(), emby_item_id, image_tag, item_id))
