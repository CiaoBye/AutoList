"""动态：提交、寻片、识别、Emby 刷新、同步通知与少量设置变更，按时间倒序。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from ..database import connect
from ..queries import timeline as queries
from ..queries.films import film_item
from ..responses import Timeline
from ..security import sanitize_sensitive_text
from ..util import json_ids, to_int
from .logs import log_events

router = APIRouter()
TIMELINE_LOG_EVENTS = {
    "playlist_imported": "导入片单", "site_added": "新增站点", "site_updated": "更新站点", "site_deleted": "删除站点",
    "settings_saved": "保存设置", "moviepilot_sites_synced": "从 MoviePilot 同步站点", "film_reidentified": "修正识别",
}
TASK_STATUS_TEXT = {
    "queued": "排队中", "running": "进行中", "completed": "已完成", "partial": "部分完成",
    "failed": "失败", "cancelled": "已取消", "interrupted": "服务重启中断", "archived": "已归档",
}
TASK_LEVEL = {"completed": "success", "partial": "warning", "failed": "error", "interrupted": "warning", "cancelled": "info"}


def _film_name(row: Any) -> str:
    return str(row["tmdb_title"] or row["chinese_title"] or row["original_title"] or "未知影片")


def _timeline_db_events(conn: Any, limit: int) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for r in queries.recent_submissions(conn, limit):
        name = _film_name(r) if r["original_title"] else str(r["torrent_name"] or "未知影片")
        if r["success"]:
            title, level, detail = f"{'已入馆' if r['library_state'] == 'in_library' else '已提交下载'}：{name}", "success", f"{r['site_name'] or '未知站点'} · {r['torrent_name']}"
        else:
            title, level, detail = f"提交失败：{name}", "error", sanitize_sensitive_text(r["message"] or "提交失败", 300)
        events.append({"id": f"submit-{r['id']}", "at": r["created_at"], "kind": "submit", "level": level, "title": title, "detail": detail, "film_id": r["film_id"]})
    for r in queries.recent_search_tasks(conn, limit):
        iids = json_ids(r["item_ids_json"]) or []
        fid = iids[0] if len(iids) == 1 else None
        title = f"寻片：{_film_name(film) if (film := film_item(conn, fid)) else '已删除的影片'}" if fid is not None else f"批量寻片 {r['total']} 部 · {r['playlist_name']}"
        st = str(r["status"])
        detail = (
            f"{TASK_STATUS_TEXT[st]} · {r['completed']} / {r['total']}" if st in {"queued", "running"} else
            f"{TASK_STATUS_TEXT[st]} · {r['matched']} 部找到合格资源" if st in {"completed", "partial"} else TASK_STATUS_TEXT.get(st, st)
        )
        if r["error_message"] and st in {"failed", "partial"}:
            detail += f" · {sanitize_sensitive_text(r['error_message'], 200)}"
        events.append({"id": f"search-{r['id']}", "at": r["updated_at"] or r["created_at"], "kind": "search", "level": TASK_LEVEL.get(st, "info"), "title": title, "detail": detail, "film_id": fid, "film_ids": iids, "task_id": r["id"], "task_status": st})
    for kind, label in (("recognition", "TMDB 识别"), ("library", "刷新 Emby 状态")):
        for r in queries.recent_playlist_tasks(conn, kind, limit):
            st = str(r["status"])
            prog = (
                f"{r['completed']} / {r['total']}" if st in {"queued", "running"} else
                f"核对 {r['total']} 部，改正 {r['corrected']} 部" if kind == "recognition" and r["mode"] == "verify" else
                f"{r['amount']} / {r['total']} 部已识别" if kind == "recognition" else f"{r['amount']} 部在 Emby 中"
            )
            detail = f"{TASK_STATUS_TEXT.get(st, st)} · {prog}" + (f" · {sanitize_sensitive_text(r['error_message'], 160)}" if r["error_message"] and st in {"failed", "partial"} else "")
            events.append({"id": f"{kind}-{r['id']}", "at": r["updated_at"] or r["created_at"], "kind": kind, "level": TASK_LEVEL.get(st, "info"), "title": f"{'按 IMDb 校准' if r['mode'] == 'verify' else label} · {r['playlist_name']}", "detail": detail, "film_id": None})
    for r in queries.recent_notifications(conn, limit):
        level = {"success": "success", "error": "error", "warning": "warning"}.get(str(r["level"]), "info")
        events.append({"id": f"notice-{r['id']}", "at": r["created_at"], "kind": "notice", "level": level, "title": str(r["title"]), "detail": sanitize_sensitive_text(r["message"] or "", 300), "film_id": None})
    return events


async def _timeline_log_events(limit: int) -> list[dict[str, Any]]:
    return [
        {
            "id": f"log-{ev.get('ts')}-{i}", "at": ev.get("ts"), "kind": "system",
            "level": {"ERROR": "error", "WARNING": "warning"}.get(str(ev.get("level") or "").upper(), "info"),
            "title": TIMELINE_LOG_EVENTS[name], "detail": sanitize_sensitive_text(str(ev.get("detail") or ev.get("movie") or ev.get("site") or ""), 300), "film_id": None,
        }
        for i, ev in enumerate(await log_events(limit=min(500, limit * 3)))
        if (name := str(ev.get("event") or "")) in TIMELINE_LOG_EVENTS
    ]


@router.get("/api/timeline", response_model=Timeline)
async def timeline(type: str = "all", film_id: int | None = None, limit: int = 120) -> dict[str, Any]:
    if type not in {"all", "films", "system"}:
        raise HTTPException(422, "不支持的动态类型")
    safe_limit = max(1, min(to_int(limit, 120), 300))
    with connect() as conn:
        events = _timeline_db_events(conn, safe_limit)
    events.extend(await _timeline_log_events(safe_limit))
    if film_id is not None:
        events = [e for e in events if e.get("film_id") == film_id or film_id in (e.get("film_ids") or [])]
    elif type == "films":
        events = [e for e in events if e.get("film_id") is not None]
    elif type == "system":
        events = [e for e in events if e.get("film_id") is None]
    events.sort(key=lambda e: str(e.get("at") or ""), reverse=True)
    for e in events:
        e.pop("film_ids", None)
    return {"items": events[:safe_limit]}
