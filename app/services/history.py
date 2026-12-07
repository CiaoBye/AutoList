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
from ..security import sanitize_sensitive_text
from ..util import first_value, rows_to_dicts, utc_now
from ..domain.titles import TitleIndex, is_transmission_downloading, normalized_download_name, strict_torrent_matches_item


DOWNLOAD_LIFECYCLE_LABELS = {
    "submitted": "已提交",
    "downloading": "下载中",
    "pending_confirmation": "待确认",
    "pending_library": "待入库",
    "organized": "已整理/已入库",
    "failed": "失败",
    "superseded": "已取代",
}


def playlist_item_snapshot(row: Mapping[str, Any]) -> dict[str, Any]:
    """Keep only non-sensitive movie identity fields for history fallback."""
    return {
        "id": row.get("id"),
        "imdb_id": row.get("imdb_id"),
        "original_title": row.get("original_title"),
        "year": row.get("year"),
        "chinese_title": row.get("chinese_title"),
        "tmdb_id": row.get("tmdb_id"),
        "tmdb_title": row.get("tmdb_title"),
        "tmdb_original_title": row.get("tmdb_original_title"),
        "tmdb_year": row.get("tmdb_year"),
        "tmdb_imdb_id": row.get("tmdb_imdb_id"),
        "library_state": row.get("library_state"),
        "library_checked_at": row.get("library_checked_at"),
    }


def _history_item_snapshot(row: dict[str, Any]) -> dict[str, Any] | None:
    current_item_id = row.get("current_playlist_item_id")
    if current_item_id is not None:
        return {
            "id": current_item_id,
            "imdb_id": row.get("playlist_imdb_id"),
            "original_title": row.get("playlist_original_title"),
            "chinese_title": row.get("playlist_chinese_title"),
            "year": row.get("playlist_year"),
            "tmdb_id": row.get("playlist_tmdb_id"),
            "tmdb_title": row.get("playlist_tmdb_title"),
            "tmdb_original_title": row.get("playlist_tmdb_original_title"),
            "tmdb_year": row.get("playlist_tmdb_year"),
            "tmdb_imdb_id": row.get("playlist_tmdb_imdb_id"),
            "library_state": row.get("playlist_library_state"),
            "library_checked_at": row.get("playlist_library_checked_at"),
        }
    raw_snapshot = row.get("playlist_item_snapshot_json")
    if not raw_snapshot:
        return None
    try:
        snapshot = json.loads(raw_snapshot) if isinstance(raw_snapshot, str) else raw_snapshot
    except (TypeError, json.JSONDecodeError):
        return None
    return snapshot if isinstance(snapshot, dict) else None


def _history_torrent_matches(row: dict[str, Any], torrent: dict[str, Any]) -> bool:
    torrent_hash = str(torrent.get("hashString") or "").strip().casefold()
    submission_hash = str(row.get("submission_hash") or "").strip().casefold()
    if torrent_hash and submission_hash and torrent_hash == submission_hash:
        return True
    torrent_name = normalized_download_name(first_value(torrent, ("name", "torrent_name"), ""))
    history_name = normalized_download_name(row.get("torrent_name"))
    if torrent_name and history_name and torrent_name == history_name:
        return True
    item = row.get("_playlist_item")
    return bool(item and strict_torrent_matches_item(item, str(first_value(torrent, ("name", "torrent_name"), ""))))


def _unfinished(torrent: dict[str, Any]) -> bool:
    """Transmission 里还没下完的种子，包括暂停、出错与排队的（已完成做种的不算）。"""
    try:
        return float(torrent.get("percentDone") or 0) < 1
    except (TypeError, ValueError):
        return is_transmission_downloading(torrent)


UNREGISTERED = re.compile(r"unregistered|not registered|torrent not (?:found|exist)|has been deleted|已被删除|不存在", re.I)


def _tracker_note(text: str) -> str:
    """Tracker 报错的简短写法：“Tracker HTTP response 522 (Unknown Error)” → “HTTP 522”。"""
    match = re.search(r"HTTP response (\d{3})", text)
    return sanitize_sensitive_text(f"HTTP {match.group(1)}" if match else text, 80)


def transfer_info(torrent: dict[str, Any]) -> dict[str, Any]:
    """一个未完成种子的下载状况：状态、进度、速度、剩余时间与连接的做种者（只读 Transmission）。"""
    def number(key: str) -> int:
        try:
            return int(float(torrent.get(key) or 0))
        except (TypeError, ValueError):
            return 0

    status = number("status")
    error_text = str(torrent.get("errorString") or "").strip()
    rate, peers = number("rateDownload"), number("peersSendingToUs")
    # Transmission 的 error：1 是 Tracker 警告、2 是 Tracker 错误（多是站点临时不可用，种子本身没问题），3 是本地错误（磁盘、权限等）。
    # 本地错误算种子“出错”；Tracker 的问题单独记在 tracker_error 里，不改变下载 / 做种的状态。
    # 例外：还没下完的种子被站点删除（Unregistered torrent 一类）再也下不完，仍算出错。
    error_code = number("error")
    try:
        unfinished = float(torrent.get("percentDone") or 0) < 1
    except (TypeError, ValueError):
        unfinished = True
    gone_from_tracker = unfinished and bool(UNREGISTERED.search(error_text))
    if error_text and (error_code == 3 or (error_code in (1, 2) and gone_from_tracker)):
        state = "error"
    elif status == 0:
        state = "paused"
    elif status in (1, 2):
        state = "checking"
    elif status == 3:
        state = "queued"
    elif torrent.get("isStalled") or ("rateDownload" in torrent and "peersSendingToUs" in torrent and rate == 0 and peers == 0):
        state = "stalled"
    else:
        state = "downloading"
    try:
        percent = round(float(torrent.get("percentDone") or 0) * 100, 1)
    except (TypeError, ValueError):
        percent = 0.0
    eta = number("eta")
    # 多久没有数据传输：从最后一次传输（从未传输时从加入时间）算起；没有这两个字段时不判断。
    reference = max(number("activityDate"), number("addedDate"))
    idle_hours = round((time.time() - reference) / 3600, 1) if reference > 0 else None
    return {
        "state": state, "percent": percent, "rate_bps": rate,
        "eta_seconds": eta if eta > 0 else None, "peers": peers,
        "error": sanitize_sensitive_text(error_text, 200) if state == "error" else None,
        "tracker_error": _tracker_note(error_text) if error_code in (1, 2) and error_text and state != "error" else None,
        "idle_hours": idle_hours,
    }


# 停滞超过这个时长（小时）提示换一个资源，并允许为同一影片再提交。
STALLED_ALERT_HOURS = 24


def long_stalled(torrent: dict[str, Any]) -> bool:
    """没有做种者、长时间没有数据传输的未完成种子：多半下不完了。"""
    info = transfer_info(torrent)
    return info["state"] == "stalled" and info["idle_hours"] is not None and info["idle_hours"] >= STALLED_ALERT_HOURS


# MoviePilot 整理失败的种子（hash → 失败原因），短时缓存，避免每次读片单都请求 MoviePilot。
ORGANIZE_CACHE_SECONDS = 300
ORGANIZE_HISTORY_PAGES = 3
_organize_cache: tuple[float, dict[str, str]] | None = None


async def organize_failures(force: bool = False) -> dict[str, str]:
    """MoviePilot 整理历史里最近一次整理失败的种子；之后整理成功（如手动整理）的不算。读取失败时返回空。"""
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
            for record in records:
                torrent_hash = str(record.get("download_hash") or "").strip().casefold()
                if torrent_hash and torrent_hash not in latest:
                    latest[torrent_hash] = record
            if len(records) < 100:
                break
    except Exception:
        return _organize_cache[1] if _organize_cache else {}
    failures = {
        torrent_hash: sanitize_sensitive_text(str(record.get("errmsg") or "整理失败"), 200)
        for torrent_hash, record in latest.items() if not record.get("status")
    }
    _organize_cache = (time.monotonic(), failures)
    return failures


TRANSFER_REASONS = {
    "downloading": "Transmission 正在下载",
    "queued": "在 Transmission 中排队等待下载",
    "checking": "Transmission 正在校验文件",
    "stalled": "下载停滞：暂时没有可连接的做种者",
    "paused": "已在 Transmission 中暂停",
    "error": "Transmission 报错",
}


def _active_history_matches(
    histories: list[dict[str, Any]], torrents: list[dict[str, Any]],
) -> tuple[dict[int, dict[str, Any]], set[int]]:
    """提交记录与 Transmission 未完成种子的对应关系：{记录编号: 种子}，以及无法唯一对应的记录。"""
    matched: dict[int, dict[str, Any]] = {}
    ambiguous: set[int] = set()
    eligible = [row for row in histories if bool(row.get("success"))]
    active_torrents = [torrent for torrent in torrents if _unfinished(torrent)]
    if not eligible or not active_torrents:
        return matched, ambiguous

    by_hash: dict[str, list[dict[str, Any]]] = {}
    by_name: dict[str, list[dict[str, Any]]] = {}
    for row in eligible:
        h = str(row.get("submission_hash") or "").strip().casefold()
        if h:
            by_hash.setdefault(h, []).append(row)
        n = normalized_download_name(row.get("torrent_name"))
        if n:
            by_name.setdefault(n, []).append(row)

    title_index: TitleIndex | None = None
    rows_by_item_id: dict[int, list[dict[str, Any]]] = {}
    for torrent in active_torrents:
        torrent_hash = str(torrent.get("hashString") or "").strip().casefold()
        if torrent_hash and torrent_hash in by_hash:
            hash_matches = by_hash[torrent_hash]
            if len(hash_matches) == 1:
                matched[int(hash_matches[0]["id"])] = torrent
                continue
            if len(hash_matches) > 1:
                ambiguous.update(int(row["id"]) for row in hash_matches)
                continue
        raw_tname = str(first_value(torrent, ("name", "torrent_name"), ""))
        name = normalized_download_name(raw_tname)
        if name and name in by_name:
            name_matches = by_name[name]
            if len(name_matches) == 1:
                matched[int(name_matches[0]["id"])] = torrent
                continue
            if len(name_matches) > 1:
                ambiguous.update(int(row["id"]) for row in name_matches)
                continue
        if title_index is None:
            unique_items: dict[int, dict[str, Any]] = {}
            for row in eligible:
                pi = row.get("_playlist_item")
                if pi and pi.get("id") is not None:
                    pid = int(pi["id"])
                    unique_items.setdefault(pid, pi)
                    rows_by_item_id.setdefault(pid, []).append(row)
            title_index = TitleIndex(list(unique_items.values()))
        identity_matches = [
            row for hit in title_index.match_strict(raw_tname)
            for row in rows_by_item_id.get(int(hit["id"]), ())
        ]
        if len(identity_matches) == 1:
            # 已经按 hash 或名称对上的种子不被片名相近的另一个种子（如换资源前的旧种子）顶掉。
            matched.setdefault(int(identity_matches[0]["id"]), torrent)
        elif len(identity_matches) > 1:
            ambiguous.update(int(row["id"]) for row in identity_matches)
    return matched, ambiguous


def _project_history_state(
    row: dict[str, Any], matched_ids: dict[int, dict[str, Any]], ambiguous_ids: set[int],
    transmission_error: bool, checked_at: str, failures: dict[str, str] | None = None,
    superseded_ids: set[int] | None = None,
) -> dict[str, Any]:
    history_id = int(row["id"])
    transfer = None
    library_state = str(row.get("playlist_library_state") or "unknown")
    if not bool(row.get("success")) and (library_state == "in_library" or history_id in (superseded_ids or set())):
        # 影片已入馆，或之后又成功提交过：这条失败只是历史，不再需要处理，原因仍保留在记录里。
        lifecycle_status, source, reason, next_action = (
            "superseded", "AutoList", row.get("message") or "提交失败", "无需操作",
        )
        status_checked_at = row.get("created_at")
    elif not bool(row.get("success")):
        lifecycle_status, source, reason, next_action = (
            "failed", "AutoList/MoviePilot", row.get("message") or "提交失败", "查看失败原因",
        )
        status_checked_at = row.get("created_at")
    elif library_state == "in_library":
        lifecycle_status, source, reason, next_action = (
            "organized", "Emby", "Emby 已找到实体媒体", "无需操作",
        )
        status_checked_at = row.get("playlist_library_checked_at") or checked_at
    elif history_id in matched_ids:
        transfer = transfer_info(matched_ids[history_id])
        reason = TRANSFER_REASONS[transfer["state"]]
        if transfer["error"]:
            reason = f"{reason}：{transfer['error']}"
        next_action = {
            "error": "到 Transmission 或 MoviePilot 处理", "paused": "在 Transmission 中继续",
            "stalled": "等待做种者上线或换一个站点的资源",
        }.get(transfer["state"], "等待下载完成")
        lifecycle_status, source = "downloading", "Transmission"
        status_checked_at = checked_at
        if transfer["state"] == "stalled" and (transfer.get("idle_hours") or 0) >= STALLED_ALERT_HOURS:
            reason = f"下载停滞超过 {STALLED_ALERT_HOURS} 小时：没有可连接的做种者"
            next_action = "在挑选台换一个资源"
    elif str(row.get("submission_hash") or "").strip().casefold() in (failures or {}):
        lifecycle_status, source = "pending_library", "MoviePilot"
        reason = f"MoviePilot 整理失败：{(failures or {})[str(row.get('submission_hash')).strip().casefold()]}"
        next_action = "在 MoviePilot 手动整理"
        status_checked_at = checked_at
    # Emby 里只有 .strm 占位时，Transmission 正在下载的优先显示下载进度。
    elif library_state == "strm":
        lifecycle_status, source, reason, next_action = (
            "pending_library", "Emby", "Emby 已找到 .strm，实体媒体尚未确认", "刷新 Emby 状态",
        )
        status_checked_at = row.get("playlist_library_checked_at") or checked_at
    elif transmission_error or history_id in ambiguous_ids or (
        library_state in {"not_found", "unknown"} and row.get("playlist_library_checked_at")
    ):
        lifecycle_status, source, reason, next_action = (
            "pending_confirmation", "Transmission/Emby", "暂时无法确认下游状态", "稍后刷新状态",
        )
        status_checked_at = row.get("playlist_library_checked_at") or checked_at
    else:
        lifecycle_status, source, reason, next_action = (
            "submitted", "MoviePilot", "已提交给 MoviePilot，等待下游服务确认", "等待下游确认",
        )
        status_checked_at = row.get("created_at")
    item = {key: value for key, value in row.items() if not key.startswith("_")}
    for key in (
        "resolved_playlist_item_id", "playlist_original_title", "playlist_chinese_title", "playlist_year",
        "playlist_imdb_id", "playlist_tmdb_id", "playlist_tmdb_title", "playlist_tmdb_original_title",
        "playlist_tmdb_year", "playlist_tmdb_imdb_id", "playlist_library_state", "playlist_library_checked_at",
        "playlist_item_id", "playlist_item_snapshot_json", "submission_hash", "current_playlist_item_id",
    ):
        item.pop(key, None)
    item["lifecycle_status"] = lifecycle_status
    item["status_label"] = DOWNLOAD_LIFECYCLE_LABELS[lifecycle_status]
    item["status_source"] = source
    item["status_reason"] = sanitize_sensitive_text(str(reason), 500)
    item["status_checked_at"] = status_checked_at
    item["next_action"] = next_action
    item["transfer"] = transfer
    if item.get("message"):
        item["message"] = sanitize_sensitive_text(item["message"])
    return item


async def projected_download_history(
    limit: int = 200, *, before_id: int | None = None, item_id: int | None = None,
) -> list[dict[str, Any]]:
    """提交记录的状态投影；``item_id`` 只取这部影片的记录（影片详情用）。"""
    safe_limit = max(1, min(limit, 5000))
    with connect() as conn:
        rows = conn.execute(
            """SELECT h.*, COALESCE(h.playlist_item_id,c.playlist_item_id) AS resolved_playlist_item_id,
                      p.id AS current_playlist_item_id,
                      p.imdb_id AS playlist_imdb_id,p.original_title AS playlist_original_title,
                      p.chinese_title AS playlist_chinese_title,p.year AS playlist_year,
                      p.tmdb_id AS playlist_tmdb_id,p.tmdb_title AS playlist_tmdb_title,
                      p.tmdb_original_title AS playlist_tmdb_original_title,p.tmdb_year AS playlist_tmdb_year,
                      p.tmdb_imdb_id AS playlist_tmdb_imdb_id,
                      p.library_state AS playlist_library_state,p.library_checked_at AS playlist_library_checked_at
               FROM download_history h
               LEFT JOIN candidates c ON c.id=h.candidate_id
               LEFT JOIN playlist_items p ON p.id=COALESCE(h.playlist_item_id,c.playlist_item_id)
               WHERE (? IS NULL OR h.id<?) AND (? IS NULL OR COALESCE(h.playlist_item_id,c.playlist_item_id)=?)
               ORDER BY h.id DESC LIMIT ?""",
            (before_id, before_id, item_id, item_id, safe_limit),
        ).fetchall()
    histories = rows_to_dicts(rows)
    if not histories:
        return []
    for row in histories:
        row["_playlist_item"] = _history_item_snapshot(row)
        snapshot = row["_playlist_item"]
        if row.get("playlist_library_state") is None and snapshot:
            row["playlist_library_state"] = snapshot.get("library_state")
        if row.get("playlist_library_checked_at") is None and snapshot:
            row["playlist_library_checked_at"] = snapshot.get("library_checked_at")
    transmission_error = False
    torrents: list[dict[str, Any]] = []
    # 只有“已提交、影片还没入馆”的记录才需要对照 Transmission 的下载进度。
    if any(bool(row.get("success")) and row.get("playlist_library_state") != "in_library" for row in histories):
        try:
            if item_id is not None:
                # 影片详情打开得很频繁：用 Transmission 的短期快照，不为每次打开都等一次实时读取。
                from .transmission_snapshot import _current_downloads_cached

                torrents, snapshot_state = await _current_downloads_cached()
                transmission_error = snapshot_state == "unknown"
            else:
                torrents = await asyncio.wait_for(TransmissionClient().current_downloads(), timeout=6)
        except Exception:
            transmission_error = True
    matched_ids, ambiguous_ids = _active_history_matches(histories, torrents)
    failures = await organize_failures()
    checked_at = utc_now()
    # 同一部影片之后又成功提交过的失败记录，算被取代。
    latest_success: dict[Any, int] = {}
    for row in histories:
        if bool(row.get("success")) and row.get("resolved_playlist_item_id") is not None:
            key = row.get("resolved_playlist_item_id")
            latest_success[key] = max(latest_success.get(key, 0), int(row["id"]))
    superseded_ids = {
        int(row["id"]) for row in histories
        if not bool(row.get("success")) and row.get("resolved_playlist_item_id") is not None
        and latest_success.get(row["resolved_playlist_item_id"], 0) > int(row["id"])
    }
    return [
        _project_history_state(row, matched_ids, ambiguous_ids, transmission_error, checked_at, failures, superseded_ids)
        for row in histories
    ]


async def clear_download_history(status: str) -> int:
    allowed = set(DOWNLOAD_LIFECYCLE_LABELS) | {"all"}
    if status not in allowed:
        raise ValueError("无效的下载历史分组")
    with connect() as conn:
        if status == "all":
            return conn.execute("DELETE FROM download_history").rowcount
    # Use the same projection as the UI, including failed precedence and orphan
    # snapshots. Keyset pagination reaches older rows even if a page has no match.
    deleted = 0
    before_id = None
    while True:
        items = await projected_download_history(limit=5000, before_id=before_id)
        if not items:
            return deleted
        before_id = min(int(item["id"]) for item in items)
        ids = [int(item["id"]) for item in items if item.get("lifecycle_status") == status]
        if ids:
            placeholders = ",".join("?" for _ in ids)
            with connect() as conn:
                deleted += conn.execute(
                    f"DELETE FROM download_history WHERE id IN ({placeholders})",  # nosec B608
                    ids,
                ).rowcount
        if len(items) < 5000:
            return deleted
