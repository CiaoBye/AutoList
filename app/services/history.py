"""Download history lifecycle projection from MoviePilot / Transmission / Emby signals."""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Mapping

from ..clients import MoviePilotClient, TransmissionClient
from ..config import settings
from ..database import connect
from ..domain.titles import TitleIndex, is_transmission_downloading, normalized_download_name, strict_torrent_matches_item
from ..security import sanitize_sensitive_text
from ..util import first_value, rows_to_dicts, utc_now

DOWNLOAD_LIFECYCLE_LABELS = {
    "submitted": "已提交", "downloading": "下载中", "pending_confirmation": "待确认",
    "pending_library": "待入库", "organized": "已整理/已入库", "failed": "失败", "superseded": "已取代",
}
UNREGISTERED = re.compile(r"unregistered|not registered|torrent not (?:found|exist)|has been deleted|已被删除|不存在", re.I)
STALLED_ALERT_HOURS = 24
ORGANIZE_CACHE_SECONDS = 300
ORGANIZE_HISTORY_PAGES = 3
_organize_cache: tuple[float, dict[str, str]] | None = None
TRANSFER_REASONS = {
    "downloading": "Transmission 正在下载", "queued": "在 Transmission 中排队等待下载",
    "checking": "Transmission 正在校验文件", "stalled": "下载停滞：暂时没有可连接的做种者",
    "paused": "已在 Transmission 中暂停", "error": "Transmission 报错",
}
_SNAPSHOT_FIELDS = (
    "imdb_id", "original_title", "chinese_title", "year", "tmdb_id", "tmdb_title",
    "tmdb_original_title", "tmdb_year", "tmdb_imdb_id", "library_state", "library_checked_at",
)
_DROP_KEYS = (
    "resolved_playlist_item_id", "playlist_item_id", "playlist_item_snapshot_json", "submission_hash",
    "current_playlist_item_id", *(f"playlist_{f}" for f in _SNAPSHOT_FIELDS),
)


def playlist_item_snapshot(row: Mapping[str, Any]) -> dict[str, Any]:
    return {"id": row.get("id"), **{f: row.get(f) for f in _SNAPSHOT_FIELDS}}


def _history_item_snapshot(row: dict[str, Any]) -> dict[str, Any] | None:
    if (cid := row.get("current_playlist_item_id")) is not None:
        return {"id": cid, **{f: row.get(f"playlist_{f}") for f in _SNAPSHOT_FIELDS}}
    if not (raw := row.get("playlist_item_snapshot_json")):
        return None
    try:
        snap = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, json.JSONDecodeError):
        return None
    return snap if isinstance(snap, dict) else None


def _history_torrent_matches(row: dict[str, Any], torrent: dict[str, Any]) -> bool:
    th, sh = str(torrent.get("hashString") or "").strip().casefold(), str(row.get("submission_hash") or "").strip().casefold()
    if th and sh and th == sh:
        return True
    tn, hn = normalized_download_name(first_value(torrent, ("name", "torrent_name"), "")), normalized_download_name(row.get("torrent_name"))
    if tn and hn and tn == hn:
        return True
    item = row.get("_playlist_item")
    return bool(item and strict_torrent_matches_item(item, str(first_value(torrent, ("name", "torrent_name"), ""))))


def _unfinished(torrent: dict[str, Any]) -> bool:
    try:
        return float(torrent.get("percentDone") or 0) < 1
    except (TypeError, ValueError):
        return is_transmission_downloading(torrent)


def _tracker_note(text: str) -> str:
    match = re.search(r"HTTP response (\d{3})", text)
    return sanitize_sensitive_text(f"HTTP {match.group(1)}" if match else text, 80)


def transfer_info(torrent: dict[str, Any]) -> dict[str, Any]:
    def num(key: str) -> int:
        try:
            return int(float(torrent.get(key) or 0))
        except (TypeError, ValueError):
            return 0

    status, err_text, rate, peers, err_code = num("status"), str(torrent.get("errorString") or "").strip(), num("rateDownload"), num("peersSendingToUs"), num("error")
    try:
        unfinished = float(torrent.get("percentDone") or 0) < 1
    except (TypeError, ValueError):
        unfinished = True
    if err_text and (err_code == 3 or (err_code in (1, 2) and unfinished and bool(UNREGISTERED.search(err_text)))):
        st = "error"
    elif status == 0:
        st = "paused"
    elif status in (1, 2):
        st = "checking"
    elif status == 3:
        st = "queued"
    elif torrent.get("isStalled") or ("rateDownload" in torrent and "peersSendingToUs" in torrent and rate == 0 and peers == 0):
        st = "stalled"
    else:
        st = "downloading"
    try:
        percent = round(float(torrent.get("percentDone") or 0) * 100, 1)
    except (TypeError, ValueError):
        percent = 0.0
    eta, ref = num("eta"), max(num("activityDate"), num("addedDate"))
    return {
        "state": st, "percent": percent, "rate_bps": rate, "eta_seconds": eta if eta > 0 else None, "peers": peers,
        "error": sanitize_sensitive_text(err_text, 200) if st == "error" else None,
        "tracker_error": _tracker_note(err_text) if err_code in (1, 2) and err_text and st != "error" else None,
        "idle_hours": round((time.time() - ref) / 3600, 1) if ref > 0 else None,
    }


def long_stalled(torrent: dict[str, Any]) -> bool:
    info = transfer_info(torrent)
    return info["state"] == "stalled" and info["idle_hours"] is not None and info["idle_hours"] >= STALLED_ALERT_HOURS


async def organize_failures(force: bool = False) -> dict[str, str]:
    global _organize_cache
    if not force and _organize_cache and time.monotonic() - _organize_cache[0] < ORGANIZE_CACHE_SECONDS:
        return _organize_cache[1]
    if not settings.mp_base_url or not settings.mp_api_key:
        return {}
    latest: dict[str, dict[str, Any]] = {}
    try:
        client = MoviePilotClient()
        for page in range(1, ORGANIZE_HISTORY_PAGES + 1):
            records = await asyncio.wait_for(client.transfer_history(page, 100), timeout=10)
            for rec in records:
                if (h := str(rec.get("download_hash") or "").strip().casefold()) and h not in latest:
                    latest[h] = rec
            if len(records) < 100:
                break
    except Exception:
        return _organize_cache[1] if _organize_cache else {}
    failures = {h: sanitize_sensitive_text(str(r.get("errmsg") or "整理失败"), 200) for h, r in latest.items() if not r.get("status")}
    _organize_cache = (time.monotonic(), failures)
    return failures


def _active_history_matches(histories: list[dict[str, Any]], torrents: list[dict[str, Any]]) -> tuple[dict[int, dict[str, Any]], set[int]]:
    matched: dict[int, dict[str, Any]] = {}
    ambiguous: set[int] = set()
    eligible = [r for r in histories if bool(r.get("success"))]
    active_torrents = [t for t in torrents if _unfinished(t)]
    if not eligible or not active_torrents:
        return matched, ambiguous
    by_hash: dict[str, list[dict[str, Any]]] = {}
    by_name: dict[str, list[dict[str, Any]]] = {}
    for row in eligible:
        if h := str(row.get("submission_hash") or "").strip().casefold():
            by_hash.setdefault(h, []).append(row)
        if n := normalized_download_name(row.get("torrent_name")):
            by_name.setdefault(n, []).append(row)
    title_index: TitleIndex | None = None
    rows_by_item: dict[int, list[dict[str, Any]]] = {}
    for torrent in active_torrents:
        th = str(torrent.get("hashString") or "").strip().casefold()
        if th and th in by_hash:
            hits = by_hash[th]
            if len(hits) == 1:
                matched[int(hits[0]["id"])] = torrent
            else:
                ambiguous.update(int(r["id"]) for r in hits)
            continue
        raw_tname = str(first_value(torrent, ("name", "torrent_name"), ""))
        if (name := normalized_download_name(raw_tname)) and name in by_name:
            hits = by_name[name]
            if len(hits) == 1:
                matched[int(hits[0]["id"])] = torrent
            else:
                ambiguous.update(int(r["id"]) for r in hits)
            continue
        if title_index is None:
            unique_items: dict[int, dict[str, Any]] = {}
            for row in eligible:
                if (pi := row.get("_playlist_item")) and pi.get("id") is not None:
                    pid = int(pi["id"])
                    unique_items.setdefault(pid, pi)
                    rows_by_item.setdefault(pid, []).append(row)
            title_index = TitleIndex(list(unique_items.values()))
        hits = [r for hit in title_index.match_strict(raw_tname) for r in rows_by_item.get(int(hit["id"]), ())]
        if len(hits) == 1:
            matched.setdefault(int(hits[0]["id"]), torrent)
        elif len(hits) > 1:
            ambiguous.update(int(r["id"]) for r in hits)
    return matched, ambiguous


def _project_history_state(
    row: dict[str, Any], matched_ids: dict[int, dict[str, Any]], ambiguous_ids: set[int],
    transmission_error: bool, checked_at: str, failures: dict[str, str] | None = None, superseded_ids: set[int] | None = None,
) -> dict[str, Any]:
    hid, transfer, lib_state = int(row["id"]), None, str(row.get("playlist_library_state") or "unknown")
    sub_hash = str(row.get("submission_hash") or "").strip().casefold()
    if not bool(row.get("success")) and (lib_state == "in_library" or hid in (superseded_ids or set())):
        status, source, reason, action, at = "superseded", "AutoList", row.get("message") or "提交失败", "无需操作", row.get("created_at")
    elif not bool(row.get("success")):
        status, source, reason, action, at = "failed", "AutoList/MoviePilot", row.get("message") or "提交失败", "查看失败原因", row.get("created_at")
    elif lib_state == "in_library":
        status, source, reason, action, at = "organized", "Emby", "Emby 已找到实体媒体", "无需操作", row.get("playlist_library_checked_at") or checked_at
    elif hid in matched_ids:
        transfer = transfer_info(matched_ids[hid])
        reason = f"{TRANSFER_REASONS[transfer['state']]}：{transfer['error']}" if transfer["error"] else TRANSFER_REASONS[transfer["state"]]
        action = {"error": "到 Transmission 或 MoviePilot 处理", "paused": "在 Transmission 中继续", "stalled": "等待做种者上线或换一个站点的资源"}.get(transfer["state"], "等待下载完成")
        status, source, at = "downloading", "Transmission", checked_at
        if transfer["state"] == "stalled" and (transfer.get("idle_hours") or 0) >= STALLED_ALERT_HOURS:
            reason, action = f"下载停滞超过 {STALLED_ALERT_HOURS} 小时：没有可连接的做种者", "在挑选台换一个资源"
    elif sub_hash in (failures or {}):
        status, source, reason, action, at = "pending_library", "MoviePilot", f"MoviePilot 整理失败：{(failures or {})[sub_hash]}", "在 MoviePilot 手动整理", checked_at
    elif lib_state == "strm":
        status, source, reason, action, at = "pending_library", "Emby", "Emby 已找到 .strm，实体媒体尚未确认", "刷新 Emby 状态", row.get("playlist_library_checked_at") or checked_at
    elif transmission_error or hid in ambiguous_ids or (lib_state in {"not_found", "unknown"} and row.get("playlist_library_checked_at")):
        status, source, reason, action, at = "pending_confirmation", "Transmission/Emby", "暂时无法确认下游状态", "稍后刷新状态", row.get("playlist_library_checked_at") or checked_at
    else:
        status, source, reason, action, at = "submitted", "MoviePilot", "已提交给 MoviePilot，等待下游服务确认", "等待下游确认", row.get("created_at")
    item = {k: v for k, v in row.items() if not k.startswith("_") and k not in _DROP_KEYS}
    item.update({
        "lifecycle_status": status, "status_label": DOWNLOAD_LIFECYCLE_LABELS[status], "status_source": source,
        "status_reason": sanitize_sensitive_text(str(reason), 500), "status_checked_at": at, "next_action": action, "transfer": transfer,
    })
    if item.get("message"):
        item["message"] = sanitize_sensitive_text(item["message"])
    return item


async def projected_download_history(limit: int = 200, *, before_id: int | None = None, item_id: int | None = None) -> list[dict[str, Any]]:
    safe_limit = max(1, min(limit, 5000))
    with connect() as conn:
        rows = conn.execute(
            "SELECT h.*, COALESCE(h.playlist_item_id,c.playlist_item_id) AS resolved_playlist_item_id, p.id AS current_playlist_item_id, "
            "p.imdb_id AS playlist_imdb_id,p.original_title AS playlist_original_title,p.chinese_title AS playlist_chinese_title,p.year AS playlist_year,"
            "p.tmdb_id AS playlist_tmdb_id,p.tmdb_title AS playlist_tmdb_title,p.tmdb_original_title AS playlist_tmdb_original_title,p.tmdb_year AS playlist_tmdb_year,"
            "p.tmdb_imdb_id AS playlist_tmdb_imdb_id,p.library_state AS playlist_library_state,p.library_checked_at AS playlist_library_checked_at "
            "FROM download_history h LEFT JOIN candidates c ON c.id=h.candidate_id LEFT JOIN playlist_items p ON p.id=COALESCE(h.playlist_item_id,c.playlist_item_id) "
            "WHERE (? IS NULL OR h.id<?) AND (? IS NULL OR COALESCE(h.playlist_item_id,c.playlist_item_id)=?) ORDER BY h.id DESC LIMIT ?",
            (before_id, before_id, item_id, item_id, safe_limit),
        ).fetchall()
    histories = rows_to_dicts(rows)
    if not histories:
        return []
    for row in histories:
        snap = row["_playlist_item"] = _history_item_snapshot(row)
        if snap:
            row["playlist_library_state"] = row.get("playlist_library_state") if row.get("playlist_library_state") is not None else snap.get("library_state")
            row["playlist_library_checked_at"] = row.get("playlist_library_checked_at") if row.get("playlist_library_checked_at") is not None else snap.get("library_checked_at")
    tx_error, torrents = False, []
    if any(bool(r.get("success")) and r.get("playlist_library_state") != "in_library" for r in histories):
        try:
            if item_id is not None:
                from .transmission_snapshot import _current_downloads_cached

                torrents, snap_state = await _current_downloads_cached()
                tx_error = snap_state == "unknown"
            else:
                torrents = await asyncio.wait_for(TransmissionClient().current_downloads(), timeout=6)
        except Exception:
            tx_error = True
    matched_ids, ambiguous_ids = _active_history_matches(histories, torrents)
    failures, checked_at = await organize_failures(), utc_now()
    latest_ok: dict[Any, int] = {}
    for row in histories:
        if bool(row.get("success")) and (key := row.get("resolved_playlist_item_id")) is not None:
            latest_ok[key] = max(latest_ok.get(key, 0), int(row["id"]))
    superseded = {int(r["id"]) for r in histories if not bool(r.get("success")) and r.get("resolved_playlist_item_id") is not None and latest_ok.get(r["resolved_playlist_item_id"], 0) > int(r["id"])}
    return [_project_history_state(r, matched_ids, ambiguous_ids, tx_error, checked_at, failures, superseded) for r in histories]


async def clear_download_history(status: str) -> int:
    if status not in (set(DOWNLOAD_LIFECYCLE_LABELS) | {"all"}):
        raise ValueError("无效的下载历史分组")
    if status == "all":
        with connect() as conn:
            return conn.execute("DELETE FROM download_history").rowcount
    deleted, before_id = 0, None
    while True:
        items = await projected_download_history(limit=5000, before_id=before_id)
        if not items:
            return deleted
        before_id = min(int(i["id"]) for i in items)
        if ids := [int(i["id"]) for i in items if i.get("lifecycle_status") == status]:
            with connect() as conn:
                deleted += conn.execute(f"DELETE FROM download_history WHERE id IN ({','.join('?' for _ in ids)})", ids).rowcount  # nosec B608
        if len(items) < 5000:
            return deleted
