"""站点配置与站点搜索记录的读写。"""

from __future__ import annotations

import sqlite3
from typing import Any

from ..util import rows_to_dicts, to_int, utc_now

SITE_FORM_COLUMNS = (
    "name", "adapter", "base_url", "api_key", "cookie", "user_agent", "priority", "timeout_seconds", "rss_url", "icon_url",
    "proxy", "limit_interval", "limit_count", "limit_gap", "enabled", "search_enabled", "supplement_only",
)


def get_site(conn: sqlite3.Connection, site_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM pt_sites WHERE id=?", (site_id,)).fetchone()


def all_sites(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return rows_to_dicts(conn.execute("SELECT * FROM pt_sites").fetchall())


def enabled_sites(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return rows_to_dicts(conn.execute("SELECT * FROM pt_sites WHERE enabled=1 ORDER BY priority,id").fetchall())


def site_display_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return rows_to_dicts(conn.execute("SELECT name,priority,icon_url FROM pt_sites").fetchall())


def searchable_site_ids(conn: sqlite3.Connection) -> list[int]:
    return [to_int(r["id"]) for r in conn.execute("SELECT id FROM pt_sites WHERE enabled=1 AND search_enabled=1 ORDER BY priority,id").fetchall()]


def searchable_site_names(conn: sqlite3.Connection, last_status: str) -> list[str]:
    return [str(r["name"]) for r in conn.execute("SELECT name FROM pt_sites WHERE enabled=1 AND search_enabled=1 AND last_status=? ORDER BY priority,id", (last_status,)).fetchall()]


def site_count(conn: sqlite3.Connection) -> int:
    return to_int(conn.execute("SELECT COUNT(*) FROM pt_sites").fetchone()[0])


def sites_with_recent_search_stats(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return rows_to_dicts(conn.execute(
        "SELECT s.*, COUNT(a.id) AS search_total, SUM(CASE WHEN a.status='success' THEN 1 ELSE 0 END) AS search_succeeded, "
        "CAST(AVG(a.duration_ms) AS INTEGER) AS search_average_ms, SUM(a.result_count) AS search_result_count, MAX(a.finished_at) AS search_last_attempt_at "
        "FROM pt_sites s LEFT JOIN search_attempts a ON a.site_id=s.id AND datetime(a.finished_at) >= datetime('now', '-30 days') GROUP BY s.id ORDER BY s.id"
    ).fetchall())


def site_search_attempts(conn: sqlite3.Connection, site_id: int, limit: int) -> list[dict[str, Any]]:
    return rows_to_dicts(conn.execute("SELECT status,result_count,duration_ms,error_code,error_message,finished_at FROM search_attempts WHERE site_id=? ORDER BY id DESC LIMIT ?", (site_id, limit)).fetchall())


def site_search_summary(conn: sqlite3.Connection, site_id: int) -> dict[str, Any]:
    return dict(conn.execute(
        "SELECT COUNT(*) AS total,SUM(CASE WHEN status='success' THEN 1 ELSE 0 END) AS succeeded, CAST(AVG(duration_ms) AS INTEGER) AS average_ms,MAX(finished_at) AS last_attempt_at "
        "FROM search_attempts WHERE site_id=?", (site_id,),
    ).fetchone())


def insert_site(conn: sqlite3.Connection, values: dict[str, Any], *, cookie_source: str | None) -> int:
    cols, now = (*SITE_FORM_COLUMNS, "created_at", "cookie_updated_at", "cookie_source"), utc_now()
    return to_int(conn.execute(
        f"INSERT INTO pt_sites({','.join(cols)}) VALUES({','.join('?' for _ in cols)})",  # nosec B608
        (*(values[c] for c in SITE_FORM_COLUMNS), now, now if cookie_source else None, cookie_source),
    ).lastrowid)


def update_site(conn: sqlite3.Connection, site_id: int, values: dict[str, Any]) -> None:
    conn.execute(f"UPDATE pt_sites SET {','.join(f'{c}=?' for c in SITE_FORM_COLUMNS)},migration_note=NULL WHERE id=?", (*(values[c] for c in SITE_FORM_COLUMNS), site_id))  # nosec B608
    if values.get("search_enabled"):
        conn.execute("UPDATE pt_sites SET auto_paused_at=NULL,auto_paused_reason=NULL WHERE id=?", (site_id,))


def set_cookie_source(conn: sqlite3.Connection, site_id: int, source: str | None) -> None:
    conn.execute("UPDATE pt_sites SET cookie_updated_at=?,cookie_source=? WHERE id=?", (utc_now() if source else None, source, site_id))


def delete_site(conn: sqlite3.Connection, site_id: int) -> None:
    conn.execute("DELETE FROM pt_sites WHERE id=?", (site_id,))


def recent_search_attempts(conn: sqlite3.Connection, site_id: int, limit: int) -> list[dict[str, Any]]:
    return rows_to_dicts(conn.execute(
        "SELECT status,finished_at FROM search_attempts WHERE site_id=? AND query_count>0 AND COALESCE(error_code,'')<>'local_busy' ORDER BY id DESC LIMIT ?", (site_id, limit),
    ).fetchall())


def pause_site(conn: sqlite3.Connection, site_id: int, reason: str) -> bool:
    return conn.execute("UPDATE pt_sites SET search_enabled=0,auto_paused_at=?,auto_paused_reason=? WHERE id=? AND search_enabled=1 AND auto_paused_at IS NULL", (utc_now(), reason[:300], site_id)).rowcount > 0


def resume_site(conn: sqlite3.Connection, site_id: int) -> bool:
    return conn.execute("UPDATE pt_sites SET search_enabled=1,auto_paused_at=NULL,auto_paused_reason=NULL WHERE id=? AND auto_paused_at IS NOT NULL", (site_id,)).rowcount > 0


def auto_paused_site_names(conn: sqlite3.Connection) -> list[str]:
    return [str(r["name"]) for r in conn.execute("SELECT name FROM pt_sites WHERE enabled=1 AND auto_paused_at IS NOT NULL ORDER BY priority,id").fetchall()]


def slow_site_ids(conn: sqlite3.Connection, threshold_ms: int, days: int = 14, min_attempts: int = 5) -> set[int]:
    return {
        int(r["site_id"]) for r in conn.execute(
            "SELECT site_id,AVG(duration_ms*1.0/query_count) AS average,COUNT(*) AS total FROM search_attempts "
            "WHERE site_id IS NOT NULL AND query_count>0 AND status='success' AND datetime(finished_at) >= datetime('now', ?) GROUP BY site_id HAVING total>=? AND average>=?",
            (f"-{days} days", min_attempts, threshold_ms),
        ).fetchall()
    }
