"""Film-centred projection of playlists, searches, the pick list and downloads.

新界面以“每一部电影”为中心：每部影片只有一个当前状态，由这里根据
识别结果、Emby、搜索任务、候选、待入馆清单、下载历史与 Transmission
统一计算。所有页面共用同一套状态，避免同一部电影在不同页面状态不一致。

计算是批量的（每类数据一次查询 + 一次 Transmission 快照），不逐片查询。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

from ..config import settings
from ..database import connect, db_read_version
from ..domain.titles import TitleIndex, canonical_item_year, normalized_download_name
from ..queries import downloads as download_queries
from ..security import signed_media_url
from ..state import forget_raw_candidate, raw_candidates
from ..util import looks_like_series, to_int, utc_now
from ..queries import upgrades as upgrade_queries
from .history import _active_history_matches, _unfinished, long_stalled, organize_failures, transfer_info
from .search import _current_downloads_cached

HASH_PATTERN = re.compile(r"[0-9a-f]{40}")

# 主状态，按入馆流程顺序排列。
FILM_STATUSES: tuple[str, ...] = (
    "unrecognized", "unchecked", "missing", "searching", "candidates", "selected", "downloading", "in_library",
)
FILM_STATUS_LABELS = {
    "unrecognized": "待识别",
    "unchecked": "待核对",
    "missing": "缺片",
    "searching": "寻片中",
    "candidates": "有候选",
    "selected": "已选定",
    "downloading": "下载中",
    "in_library": "已入馆",
}
# 异常以标记挂在影片上，不改变主状态。
FILM_ISSUE_LABELS = {
    "no_eligible": "等待资源",
    "submit_failed": "提交失败",
    "context_expired": "候选已过期",
    "organize_failed": "整理失败",
    "download_stalled": "下载停滞",
    "upgradable": "可升级",
    "upgrade_ready": "有升级候选",
    "duplicate": "重复版本",
}
# 已入馆影片的画质低于它才算“可升级”（只升到 2160p）。
UPGRADE_TARGET_TIER = 2160
# 画质档（按画面宽度归类，见 clients/emby.py 的 quality_tier）。
QUALITY_TIERS = (2160, 1080, 720, 480)


@dataclass
class _Signals:
    """Batched per-item signals gathered before status resolution."""

    active_search: set[int] = field(default_factory=set)
    searched: set[int] = field(default_factory=set)
    # 升级搜索（洗版）：已找到合格候选的影片，与最近已搜过升级的影片。
    upgrade_ready: set[int] = field(default_factory=set)
    upgrade_recent: set[int] = field(default_factory=set)
    eligible: dict[int, list[str]] = field(default_factory=dict)
    selected: dict[int, list[str]] = field(default_factory=dict)
    submitted: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    last_submit_failed: set[int] = field(default_factory=set)
    downloading_active: set[int] = field(default_factory=set)
    # 正在下载的影片在 Transmission 里的状况（stalled / paused / error 等），用于影片状态的补充说明。
    transfer_states: dict[int, str] = field(default_factory=dict)
    # 停滞超过 STALLED_ALERT_HOURS 的下载，与 MoviePilot 整理失败的影片。
    stalled_long: set[int] = field(default_factory=set)
    # 有没停滞的下载在进行的影片：换了资源之后，旧的停滞种子还留在 Transmission 里也不再算“下载停滞”。
    healthy: set[int] = field(default_factory=set)
    # 每部影片未下完的种子，以及没停滞的那些里最近一次加入的时间（用于找出被新资源取代的停滞旧种子）。
    active: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    newest_healthy: dict[int, int] = field(default_factory=dict)
    organize_failed: set[int] = field(default_factory=set)
    # 不是经 AutoList 提交、但 Transmission 里确有对应种子的影片（在 MoviePilot 或 Transmission 里手动添加）。
    external: set[int] = field(default_factory=set)
    transmission_state: str = "unknown"
    # 仍有可用下载上下文的候选（加密存库，7 天有效）。
    contexts: set[str] = field(default_factory=set)


def _note_active(signals: _Signals, item_id: int, torrent: dict[str, Any]) -> None:
    """记下影片的一个未下完的种子；同一部影片有多个时，只要有一个没停滞就不算停滞。"""
    signals.downloading_active.add(item_id)
    signals.active.setdefault(item_id, []).append(torrent)
    if long_stalled(torrent):
        if item_id not in signals.healthy:
            signals.stalled_long.add(item_id)
            signals.transfer_states[item_id] = transfer_info(torrent)["state"]
        return
    signals.healthy.add(item_id)
    signals.newest_healthy[item_id] = max(signals.newest_healthy.get(item_id, 0), to_int(torrent.get("addedDate")))
    signals.stalled_long.discard(item_id)
    signals.transfer_states[item_id] = transfer_info(torrent)["state"]


def _placeholders(values: Iterable[Any]) -> str:
    return ",".join("?" for _ in values)


def _snapshot_item_ids(raw: Any) -> list[int] | None:
    if raw is None:
        return None
    try:
        values = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(values, list):
        return None
    return [to_int(value) for value in values if str(value).isdigit()]


def _active_search_items(conn: Any, item_ids: set[int]) -> set[int]:
    active: set[int] = set()
    for task in conn.execute(
        "SELECT playlist_id,range_start,range_end,item_ids_json,done_item_ids_json FROM search_tasks WHERE status IN ('queued','running')"
    ).fetchall():
        # 任务进行中已搜完的影片按搜索结果显示（待挑选 / 无合格资源），不再等整批结束。
        done = set(_snapshot_item_ids(task["done_item_ids_json"]) or [])
        snapshot = _snapshot_item_ids(task["item_ids_json"])
        if snapshot is not None:
            active.update(item_id for item_id in snapshot if item_id in item_ids and item_id not in done)
            continue
        for row in conn.execute(
            "SELECT id FROM playlist_items WHERE playlist_id=? AND rank_no BETWEEN ? AND ?",
            (task["playlist_id"], task["range_start"], task["range_end"]),
        ).fetchall():
            if to_int(row["id"]) in item_ids and to_int(row["id"]) not in done:
                active.add(to_int(row["id"]))
    return active


def current_candidate_tasks(conn: Any, item_ids: Iterable[int]) -> dict[int, list[int]]:
    """每部影片当前有效的候选来源任务（批量单次查询重试链，消除 N+1）。"""
    ids = sorted({to_int(item_id) for item_id in item_ids})
    if not ids:
        return {}
    latest = conn.execute(
        f"""SELECT playlist_item_id, MAX(task_id) AS task_id FROM candidates
            WHERE playlist_item_id IN ({_placeholders(ids)}) GROUP BY playlist_item_id""",  # nosec B608
        ids,
    ).fetchall()
    if not latest:
        return {}
    # 一次性拉取所有 retry 任务映射，避免按任务逐条查库。
    retry_parents = {
        int(r[0]): int(r[1])
        for r in conn.execute("SELECT id, parent_task_id FROM search_tasks WHERE trigger='retry' AND parent_task_id IS NOT NULL").fetchall()
    }
    chains: dict[int, list[int]] = {}
    for row in latest:
        chain: list[int] = []
        task_id: int | None = int(row[1])
        while task_id and task_id not in chain:
            chain.append(task_id)
            task_id = retry_parents.get(task_id)
        chains[int(row[0])] = chain
    return chains


_SIGNALS_CACHE: dict[tuple[Any, ...], _Signals] = {}


def _clone_signals(s: _Signals) -> _Signals:
    return _Signals(
        active_search=s.active_search,
        searched=s.searched,
        upgrade_ready=s.upgrade_ready,
        upgrade_recent=s.upgrade_recent,
        eligible=s.eligible,
        selected=s.selected,
        submitted=s.submitted,
        last_submit_failed=s.last_submit_failed,
        contexts=s.contexts,
    )


def _collect_signals(conn: Any, items: list[dict[str, Any]]) -> _Signals:
    signals = _Signals()
    item_ids = {to_int(item["id"]) for item in items}
    if not item_ids:
        return signals
    ids = sorted(item_ids)
    # 读透缓存：绑定精确 SQLite data_version + 写版本号 + 60s 时间窗（覆盖 7 天过期边界）+ 上下文密钥指纹。
    from ..contexts import _key_id
    cache_key = (db_read_version(conn), int(time.time() // 60), _key_id(), tuple(ids))
    cached = _SIGNALS_CACHE.get(cache_key)
    if cached is not None:
        return _clone_signals(cached)
    marks = _placeholders(ids)
    signals.active_search = _active_search_items(conn, item_ids)
    meta = {to_int(item["id"]): item for item in items}
    last_attempt: dict[int, str] = {}
    signals.searched = set()
    for row in conn.execute(
        f"SELECT playlist_item_id, MAX(finished_at) AS finished FROM search_attempts WHERE playlist_item_id IN ({marks}) GROUP BY playlist_item_id",  # nosec B608
        ids,
    ).fetchall():
        item_id = int(row[0])
        finished = str(row[1] or "")
        last_attempt[item_id] = finished
        cleared_at = meta[item_id].get("candidates_cleared_at")
        if not (cleared_at and finished <= str(cleared_at)):
            signals.searched.add(item_id)
    chains = current_candidate_tasks(conn, ids)
    if chains:
        all_task_ids = sorted({tid for tlist in chains.values() for tid in tlist})
        t_marks = _placeholders(all_task_ids)
        c_item_ids = list(chains)
        c_marks = _placeholders(c_item_ids)
        chain_sets = {iid: set(tlist) for iid, tlist in chains.items()}
        for iid in chains:
            signals.eligible[iid] = []
        for row in conn.execute(
            f"""SELECT playlist_item_id, task_id, id FROM candidates
                WHERE playlist_item_id IN ({c_marks}) AND task_id IN ({t_marks}) AND eligibility='eligible'""",  # nosec B608
            (*c_item_ids, *all_task_ids),
        ).fetchall():
            iid = int(row[0])
            if int(row[1]) in chain_sets[iid]:
                signals.eligible[iid].append(str(row[2]))
    for row in conn.execute(
        f"""SELECT c.playlist_item_id, c.id FROM selection_items sel JOIN candidates c ON c.id=sel.candidate_id
            WHERE c.playlist_item_id IN ({marks})""",  # nosec B608
        ids,
    ).fetchall():
        signals.selected.setdefault(int(row[0]), []).append(str(row[1]))
    # 拆成走 idx_download_history_item 索引的主分支与 NULL 兜底分支，避免 COALESCE 触发全表扫描。
    history_rows = conn.execute(
        f"""SELECT h.id, h.success, h.submission_hash, h.torrent_name, h.created_at, h.playlist_item_id AS item_id
            FROM download_history h WHERE h.playlist_item_id IN ({marks})
            UNION ALL
            SELECT h.id, h.success, h.submission_hash, h.torrent_name, h.created_at, c.playlist_item_id AS item_id
            FROM download_history h JOIN candidates c ON c.id=h.candidate_id
            WHERE h.playlist_item_id IS NULL AND c.playlist_item_id IN ({marks})
            ORDER BY id""",  # nosec B608
        (*ids, *ids),
    ).fetchall()
    latest_by_item: dict[int, bool] = {}
    failed_at: dict[int, tuple[int, str]] = {}
    for row in history_rows:
        item_id = int(row["item_id"])
        latest_by_item[item_id] = bool(row["success"])
        if row["success"]:
            signals.submitted.setdefault(item_id, []).append(dict(row))
        else:
            failed_at[item_id] = (int(row["id"]), str(row["created_at"] or ""))
    signals.last_submit_failed = {
        item_id for item_id, success in latest_by_item.items()
        if not success
        and failed_at[item_id][0] > to_int(meta[item_id].get("failure_dismissed_id") if item_id in meta else 0)
        and not (last_attempt.get(item_id, "") > failed_at[item_id][1])
    }
    signals.upgrade_ready = upgrade_queries.ready_item_ids(conn, ids)
    signals.upgrade_recent = upgrade_queries.recently_searched_ids(conn)
    cand_ids = sorted({cid for cids in (*signals.eligible.values(), *signals.selected.values()) for cid in cids})
    signals.contexts = raw_candidates.available(cand_ids, conn=conn) if cand_ids else set()
    if len(_SIGNALS_CACHE) > 16:
        _SIGNALS_CACHE.clear()
    _SIGNALS_CACHE[cache_key] = signals
    return _clone_signals(signals)


# 手动添加的种子下完并整理后会一直在 Transmission 里做种；超过这个天数仍不见入馆的，不再当作“等待入馆”。
EXTERNAL_FINISHED_DAYS = 7


def _torrent_hash(torrent: dict[str, Any]) -> str:
    return str(torrent.get("hashString") or "").strip().casefold()


async def _attach_transmission(
    signals: _Signals, items_by_id: dict[int, dict[str, Any]], live: list[dict[str, Any]] | None = None,
) -> None:
    """``live`` 给出时（本轮刚实时读到的列表）直接用它，不再读缓存；缓存读取失败时会沿用旧结果，只适合展示。"""
    torrents, state = (live, "known_present" if live else "known_empty") if live is not None else await _current_downloads_cached()
    signals.transmission_state = state
    if state == "unknown":
        return
    failures = await organize_failures() if signals.submitted else {}
    histories: list[dict[str, Any]] = []
    for item_id, rows in signals.submitted.items():
        for row in rows:
            histories.append({**row, "_playlist_item": items_by_id.get(item_id)})
    matched, _ambiguous = _active_history_matches(histories, torrents)
    for row in histories:
        if to_int(row["id"]) in matched:
            _note_active(signals, to_int(row["item_id"]), matched[to_int(row["id"])])
    for row in histories:
        if str(row.get("submission_hash") or "").strip().casefold() in failures and to_int(row["id"]) not in matched:
            signals.organize_failed.add(to_int(row["item_id"]))
    known_hashes = {str(row.get("submission_hash") or "").strip().casefold() for row in histories}
    await _attach_external(signals, items_by_id, torrents, known_hashes, failures)


# 种子名与影片的严格匹配很费 CPU（每对要做标题切词），而种子和影片都很少变：按（种子名、影片、影片的标题字段）记住结果，
# 没记过的一批放到线程里算，避免卡住事件循环（藏馆、挑选等页面的请求同时在等）。
_NAME_MATCH_FIELDS = ("original_title", "chinese_title", "tmdb_title", "tmdb_original_title", "year", "tmdb_year", "tmdb_alt_titles_json")
_NAME_MATCH_LIMIT = 200_000
_name_matches: dict[tuple[str, int, int], bool] = {}


def _item_signature(item: dict[str, Any]) -> int:
    return hash(tuple(str(item.get(field) or "") for field in _NAME_MATCH_FIELDS))


def _match_key(name: str, item: dict[str, Any]) -> tuple[str, int, int]:
    return (name, to_int(item["id"]), _item_signature(item))


def _external_matches(
    torrent: dict[str, Any], entry: dict[str, Any] | None, title_index: TitleIndex, by_tmdb: dict[int, list[int]],
) -> list[int]:
    """一个种子对应片单里的哪些影片：先看识别出的 TMDB 编号，识别不出时经倒排索引按片名与年份匹配，且只认唯一的一部。"""
    name = str(torrent.get("name") or "")
    if entry and entry.get("media_type") == "tv" or looks_like_series(name):
        return []
    if entry and entry.get("tmdb_id"):
        return by_tmdb.get(to_int(entry["tmdb_id"]), []) if entry.get("media_type") == "movie" else []
    found = title_index.match_strict(name)
    if len({to_int(item.get("tmdb_id")) or to_int(item["id"]) for item in found}) != 1:
        return []
    return [to_int(item["id"]) for item in found]


async def _attach_external(
    signals: _Signals, items_by_id: dict[int, dict[str, Any]], torrents: list[dict[str, Any]],
    known_hashes: set[str], failures: dict[str, str],
) -> None:
    """Transmission 里不是经 AutoList 提交、却对得上片单影片的种子，也算这部影片的下载。"""
    items = [item for item in items_by_id.values() if item.get("library_state") != "in_library"]
    unknown = [torrent for torrent in torrents if _torrent_hash(torrent) and _torrent_hash(torrent) not in known_hashes]
    if not items or not unknown:
        return
    by_tmdb: dict[int, list[int]] = {}
    for item in items:
        if item.get("tmdb_id"):
            by_tmdb.setdefault(to_int(item["tmdb_id"]), []).append(to_int(item["id"]))
    with connect() as conn:
        media = download_queries.torrent_media(conn, [_torrent_hash(torrent) for torrent in unknown])
    cutoff = time.time() - EXTERNAL_FINISHED_DAYS * 86400
    best: dict[int, dict[str, Any]] = {}
    running: dict[int, list[dict[str, Any]]] = {}
    title_index: TitleIndex | None = None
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
        for item_id in matched_ids:
            if _unfinished(torrent):
                running.setdefault(item_id, []).append(torrent)
            current = best.get(item_id)
            rank = (_unfinished(torrent), to_int(torrent.get("addedDate")))
            if current is None or rank > (_unfinished(current), to_int(current.get("addedDate"))):
                best[item_id] = torrent
    if not failures and any(not _unfinished(torrent) for torrent in best.values()):
        failures = await organize_failures()
    for item_id, torrent in best.items():
        signals.external.add(item_id)
        if item_id in running:
            for active in running[item_id]:
                _note_active(signals, item_id, active)
        elif _torrent_hash(torrent) in failures:
            signals.organize_failed.add(item_id)


def _resolve(item: dict[str, Any], signals: _Signals) -> tuple[str, list[str], str | None]:
    """Return (status, issues, transfer) following the documented priority order."""
    item_id = to_int(item["id"])
    issues: list[str] = []
    if item_id in signals.last_submit_failed:
        issues.append("submit_failed")
    library_state = str(item.get("library_state") or "unknown")
    if library_state == "in_library":
        # 已经入馆：过去那次提交失败（常见是 MoviePilot 提交超时，但种子其实已加入并下完）已不再是待处理的问题。
        item_tier = to_int(item.get("library_tier") or 0)
        # Emby 里有多个实体版本：只提示（占空间），不自动处理。
        marks = ["duplicate"] if to_int(item.get("library_copies") or 0) > 1 else []
        if settings.upgrade_enabled:
            if item_id in signals.upgrade_ready:
                marks.append("upgrade_ready")
            elif 0 < item_tier < UPGRADE_TARGET_TIER and item_id not in signals.upgrade_recent:
                marks.append("upgradable")
        return "in_library", marks, None
    if item_id in signals.submitted or item_id in signals.external:
        if item_id in signals.external:
            # 已有外部下载在进行（手动添加的），之前那次提交失败不再是待处理的问题（CONTEXT.md L19）。
            issues = [issue for issue in issues if issue != "submit_failed"]
        if item_id in signals.downloading_active:
            state = signals.transfer_states.get(item_id, "downloading")
            transfer = state if state in {"stalled", "paused", "error"} else "active"
            if item_id in signals.stalled_long:
                issues.append("download_stalled")
        elif signals.transmission_state == "unknown":
            transfer = "unknown"
        else:
            # 已提交但 Transmission 中不在下载：可能已完成、等待 MoviePilot 整理或 Emby 入库。
            transfer = "waiting_library"
            if item_id in signals.organize_failed:
                issues.append("organize_failed")
        return "downloading", issues, transfer
    selected = signals.selected.get(item_id)
    if selected:
        if not any(candidate_id in signals.contexts for candidate_id in selected):
            issues.append("context_expired")
        return "selected", issues, None
    if item_id in signals.active_search:
        return "searching", issues, None
    eligible = signals.eligible.get(item_id) or []
    if eligible:
        if not any(candidate_id in signals.contexts for candidate_id in eligible):
            issues.append("context_expired")
        return "candidates", issues, None
    if item_id in signals.searched:
        issues.append("no_eligible")
    if item.get("tmdb_id") is None:
        return "unrecognized", issues, None
    if library_state == "unknown":
        # Emby 未配置、从未检查或查询失败：不能把“无法确认”当作缺片。
        return "unchecked", issues, None
    return "missing", issues, None


# 尚未查询 fanart.tv 时的版本号。1.49 及之前用过 “0” 并被浏览器长期缓存，换一个值避开旧缓存。
FANART_PENDING_VERSION = "pending"


def fanart_version(poster: str | None) -> str:
    """海报地址的版本参数：随所选 fanart 海报变化，未查询时为固定的待定值。"""
    return hashlib.sha1(poster.encode("utf-8")).hexdigest()[:10] if poster else FANART_PENDING_VERSION


def backdrop_url(item: dict[str, Any]) -> str | None:
    """影片详情横幅：fanart.tv 剧照优先，其次 TMDB 剧照；确认都没有时不生成地址。"""
    if not item.get("tmdb_id") or not (settings.fanart_api_key or settings.tmdb_api_key):
        return None
    fanart, tmdb = item.get("fanart_backdrop_url"), item.get("tmdb_backdrop_path")
    if fanart == "" and tmdb == "":
        return None
    return signed_media_url(f"/api/playlist-items/{item['id']}/backdrop?v={fanart_version(fanart or tmdb or None)}")


def poster_url(item: dict[str, Any]) -> str | None:
    """海报来源优先级：fanart.tv → Emby → TMDB。

    fanart.tv 尚未查过（NULL）时也走 fanart 地址，由服务端现查并在没有海报时就地回退；
    ``v`` 随 fanart 海报地址变化，重新识别后浏览器不会继续显示旧海报。
    """
    fanart = item.get("fanart_poster_url")
    if settings.fanart_api_key and item.get("tmdb_id") and fanart != "":
        return signed_media_url(f"/api/playlist-items/{item['id']}/fanart-poster?v={fanart_version(fanart)}")
    if item.get("emby_item_id") and item.get("emby_image_tag"):
        return signed_media_url(f"/api/playlist-items/{item['id']}/poster?tag={item['emby_image_tag']}")
    # 未配置 TMDB 时不生成海报地址，避免每张海报都请求一次注定失败的代理。
    if item.get("tmdb_id") and item.get("tmdb_poster_path") != "" and settings.tmdb_api_key:
        return signed_media_url(f"/api/playlist-items/{item['id']}/tmdb-poster")
    return None


def _sign_media(path: str, has_token: bool) -> str:
    return signed_media_url(path) if has_token else path


def film_summary(item: dict[str, Any], status: str, issues: list[str], transfer: str | None, *, _env: tuple[bool, bool, bool] | None = None) -> dict[str, Any]:
    iid = item["id"]
    if type(iid) is not int:
        iid = to_int(iid)
    pid = item["playlist_id"]
    if type(pid) is not int:
        pid = to_int(pid)
    if _env is None:
        purl = poster_url(item)
    else:
        has_fanart, has_tmdb, has_token = _env
        fanart = item.get("fanart_poster_url")
        if has_fanart and item.get("tmdb_id") and fanart != "":
            purl = _sign_media(f"/api/playlist-items/{iid}/fanart-poster?v={fanart_version(fanart)}", has_token)
        elif item.get("emby_item_id") and item.get("emby_image_tag"):
            purl = _sign_media(f"/api/playlist-items/{iid}/poster?tag={item['emby_image_tag']}", has_token)
        elif has_tmdb and item.get("tmdb_id") and item.get("tmdb_poster_path") != "":
            purl = _sign_media(f"/api/playlist-items/{iid}/tmdb-poster", has_token)
        else:
            purl = None
    watched = item.get("watched")
    return {
        "id": iid,
        "playlist_id": pid,
        "rank_no": item.get("rank_no"),
        "title": item["tmdb_title"] or item["chinese_title"] or item["original_title"],
        "original_title": item["tmdb_original_title"] or item["original_title"],
        "year": canonical_item_year(item),
        "tmdb_id": item.get("tmdb_id"),
        "imdb_id": item.get("tmdb_imdb_id") or item.get("imdb_id"),
        "library_state": item.get("library_state"),
        "library_tier": item.get("library_tier"),
        "watched": None if watched is None else bool(watched),
        "status": status,
        "status_label": FILM_STATUS_LABELS[status],
        "issues": issues,
        "issue_labels": [FILM_ISSUE_LABELS[issue] for issue in issues] if issues else [],
        "transfer": transfer,
        "poster_url": purl,
    }


async def project_films(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compute the unified status for a batch of playlist items."""
    if not items:
        return []
    import os

    with connect() as conn:
        signals = _collect_signals(conn, items)
    await _attach_transmission(signals, {to_int(item["id"]): item for item in items})
    env = (bool(settings.fanart_api_key), bool(settings.tmdb_api_key), bool(os.getenv("AUTOLIST_ACCESS_TOKEN", "").strip()))
    return [film_summary(item, *_resolve(item, signals), _env=env) for item in items]


def items_with_usable_candidates(items: list[dict[str, Any]]) -> set[int]:
    """这些影片里，哪些还有一个下载上下文没过期的合格候选（过期的候选提交不了，要重新寻片）。"""
    if not items:
        return set()
    with connect() as conn:
        signals = _collect_signals(conn, items)
    return {
        item_id for item_id, candidate_ids in signals.eligible.items()
        if any(candidate_id in signals.contexts for candidate_id in candidate_ids)
    }


async def replaced_stalled_torrents(items: list[dict[str, Any]], live: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """换了资源之后留在 Transmission 里的停滞旧种子：同一部影片已有更晚加入、没停滞的下载。

    ``keep_data`` 为真表示旧种子与新种子是同一个发布名（跨站点的同一资源共用同样的文件），删任务时不能删文件。"""
    with connect() as conn:
        signals = _collect_signals(conn, items)
    await _attach_transmission(signals, {to_int(item["id"]): item for item in items}, live)
    replaced: dict[str, dict[str, Any]] = {}
    for item_id, torrents in signals.active.items():
        newest = signals.newest_healthy.get(item_id)
        if not newest:
            continue
        healthy_names = {
            normalized_download_name(torrent.get("name")) for torrent in torrents
            if not long_stalled(torrent)
        }
        for torrent in torrents:
            torrent_hash = _torrent_hash(torrent)
            if not long_stalled(torrent) or to_int(torrent.get("addedDate")) >= newest or not HASH_PATTERN.fullmatch(torrent_hash):
                continue
            replaced[torrent_hash] = {
                "item_id": item_id, "hash": torrent_hash, "name": str(torrent.get("name") or ""),
                "keep_data": normalized_download_name(torrent.get("name")) in healthy_names,
            }
    return list(replaced.values())


def status_counts(films: list[dict[str, Any]]) -> dict[str, int]:
    counts = {status: 0 for status in FILM_STATUSES}
    counts["all"] = len(films)
    for issue in FILM_ISSUE_LABELS:
        counts[f"issue:{issue}"] = 0
    for tier in QUALITY_TIERS:
        counts[f"tier:{tier}"] = 0
    counts["tier:unknown"] = 0
    counts["watch:watched"] = 0
    counts["watch:unwatched"] = 0
    valid_tiers = set(QUALITY_TIERS)
    for film in films:
        st = film["status"]
        counts[st] += 1
        for issue in film["issues"]:
            k = f"issue:{issue}"
            if k in counts:
                counts[k] += 1
        if st == "in_library":
            tier = film.get("library_tier")
            counts[f"tier:{tier}" if tier in valid_tiers else "tier:unknown"] += 1
        w = film.get("watched")
        if w is True:
            counts["watch:watched"] += 1
        elif w is False:
            counts["watch:unwatched"] += 1
    return counts


def matches_query(film: dict[str, Any], query: str) -> bool:
    needle = query.strip().casefold()
    if not needle:
        return True
    for value in (film["title"], film["original_title"], film["imdb_id"], film["year"], film["rank_no"]):
        if value is not None and needle in str(value).casefold():
            return True
    return False


def reidentify_item(item_id: int, media: dict[str, Any], fallback_imdb: str | None = None) -> None:
    """Replace a film's TMDB identity (re-recognition or manual choice).

    与首次识别不同，这里整体替换身份：海报路径按新结果重写（没有则清空待补取），
    Emby 匹配结果作废并交给调用方重新核对，避免沿用错误影片的海报与入库状态。
    """
    from .recognition import tmdb_item_values, tmdb_original_language, tmdb_poster_path

    values = tmdb_item_values(media, fallback_imdb)
    with connect() as conn:
        old = conn.execute("SELECT tmdb_id FROM playlist_items WHERE id=?", (item_id,)).fetchone()
        changed = bool(old and to_int(old["tmdb_id"]) != to_int(values[0]))
        conn.execute(
            """UPDATE playlist_items
               SET tmdb_id=?,tmdb_title=?,tmdb_original_title=?,tmdb_year=?,tmdb_imdb_id=?,tmdb_checked_at=?,
                   tmdb_poster_path=?,tmdb_original_language=?,fanart_poster_url=NULL,
                   fanart_backdrop_url=NULL,tmdb_backdrop_path=NULL,
                   tmdb_alt_titles_json=CASE WHEN tmdb_id IS ? THEN tmdb_alt_titles_json ELSE NULL END,
                   tmdb_title_zh_checked_at=CASE WHEN tmdb_id IS ? THEN tmdb_title_zh_checked_at ELSE NULL END,
                   emby_item_id=NULL,emby_image_tag=NULL,library_state='unknown',library_checked_at=NULL
               WHERE id=?""",
            (*values, tmdb_poster_path(media), tmdb_original_language(media), values[0], values[0], item_id),
        )
        stale: list[str] = []
        if changed:
            # 换成了另一部影片：之前为旧影片搜到的候选、选定与下载上下文都不再适用，整部作废，需要重新寻片。
            stale = [row["id"] for row in conn.execute("SELECT id FROM candidates WHERE playlist_item_id=?", (item_id,)).fetchall()]
            conn.execute("DELETE FROM candidates WHERE playlist_item_id=?", (item_id,))
    for candidate_id in stale:
        forget_raw_candidate(candidate_id)


# 候选的保留天数：与下载上下文的有效期一致。过了没选定的候选会被自动清除，影片回到“缺片”。
CANDIDATE_RETENTION_DAYS = 7


def clear_candidates(item_id: int) -> int:
    """清除一部影片没选定的候选（已选定的保留），让它回到“缺片”、重新进入批量寻片；返回清除的条数。"""
    with connect() as conn:
        stale = [row["id"] for row in conn.execute(
            """SELECT id FROM candidates WHERE playlist_item_id=?
               AND id NOT IN (SELECT candidate_id FROM selection_items) AND submitted_at IS NULL""", (item_id,),
        ).fetchall()]
        conn.executemany("DELETE FROM candidates WHERE id=?", [(candidate_id,) for candidate_id in stale])
        # 这之前的寻片不再算“寻过片”；等待资源的退避也一并清零，下一批就能再搜。
        conn.execute(
            "UPDATE playlist_items SET candidates_cleared_at=?, wait_streak=0, next_search_at=NULL WHERE id=?", (utc_now(), item_id),
        )
    for candidate_id in stale:
        forget_raw_candidate(candidate_id)
    return len(stale)


def dismiss_submit_failure(item_id: int) -> None:
    """忽略这部影片目前的提交失败标记：到现在为止的失败不再算（提交记录本身保留）。"""
    with connect() as conn:
        latest = conn.execute(
            """SELECT MAX(h.id) FROM download_history h LEFT JOIN candidates c ON c.id=h.candidate_id
               WHERE COALESCE(h.playlist_item_id, c.playlist_item_id)=?""", (item_id,),
        ).fetchone()[0]
        conn.execute("UPDATE playlist_items SET failure_dismissed_id=? WHERE id=?", (to_int(latest), item_id))


def clear_stale_candidates() -> int:
    """超过保留天数仍没选定的候选自动清除，对应的影片回到“缺片”；返回清除候选的影片数。

    只处理“有合格候选却一直没选”的影片：已选定的、已提交的不动；等待资源的影片（只有被排除的候选）按自己的退避复查，不在此列。"""
    from datetime import datetime, timedelta, timezone

    cutoff = (datetime.now(timezone.utc) - timedelta(days=CANDIDATE_RETENTION_DAYS)).isoformat()
    with connect() as conn:
        due = [to_int(row["playlist_item_id"]) for row in conn.execute(
            """SELECT c.playlist_item_id FROM candidates c
               JOIN playlist_items p ON p.id=c.playlist_item_id
               WHERE c.eligibility='eligible' AND c.submitted_at IS NULL
                 AND c.playlist_item_id NOT IN (SELECT c2.playlist_item_id FROM selection_items s JOIN candidates c2 ON c2.id=s.candidate_id)
               GROUP BY c.playlist_item_id HAVING MAX(c.created_at) < ?""", (cutoff,),
        ).fetchall()]
    for item_id in due:
        clear_candidates(item_id)
    return len(due)


def store_library_state(item_id: int, state: str, emby_item_id: str | None, image_tag: str | None) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE playlist_items SET library_state=?,library_checked_at=?,emby_item_id=?,emby_image_tag=? WHERE id=?",
            (state, utc_now(), emby_item_id, image_tag, item_id),
        )
