"""站点连续失败自动暂停与恢复。"""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
from typing import Any
from ..logs import event_logger
from ..queries import sites as queries
AUTO_PAUSE_FAILURES, RECENT_SUCCESS_GRACE = 5, timedelta(hours=1)
def _parse(value: Any) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
def maybe_auto_pause(conn: Any, site_id: int, site_name: str) -> bool:
    attempts = queries.recent_search_attempts(conn, site_id, AUTO_PAUSE_FAILURES + 1)
    streak = next((i for i, a in enumerate(attempts) if a["status"] == "success"), len(attempts))
    if streak < AUTO_PAUSE_FAILURES:
        return False
    if streak < len(attempts) and (sa := _parse(attempts[streak]["finished_at"])) and datetime.now(timezone.utc) - sa < RECENT_SUCCESS_GRACE:
        return False
    reason = f"连续 {streak} 次搜索失败"
    if not queries.pause_site(conn, site_id, reason):
        return False
    event_logger().warning("site_auto_paused", extra={"site": site_name, "detail": f"站点【{site_name}】{reason}，已暂停搜索，检测恢复后自动启用"})
    return True
def resume_after_check(conn: Any, site_id: int, site_name: str) -> bool:
    if not queries.resume_site(conn, site_id):
        return False
    event_logger().info("site_auto_resumed", extra={"site": site_name, "detail": f"站点【{site_name}】检测正常，已恢复搜索"})
    return True
