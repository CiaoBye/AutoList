"""升级搜索（洗版）查询。"""
from __future__ import annotations
import sqlite3
from ..util import json_ids
RECENT_DAYS = 30
def ready_item_ids(conn: sqlite3.Connection, item_ids: list[int]) -> set[int]:
    if not item_ids:
        return set()
    upgrade_tids = [int(r[0]) for r in conn.execute("SELECT id FROM search_tasks WHERE upgrade_above IS NOT NULL").fetchall()]
    if not upgrade_tids:
        return set()
    return {
        int(row[0]) for row in conn.execute(
            f"SELECT DISTINCT p.id FROM candidates c JOIN playlist_items p ON p.id=c.playlist_item_id "
            f"WHERE c.task_id IN ({','.join('?' for _ in upgrade_tids)}) AND c.eligibility='eligible' AND p.library_state='in_library' "
            f"AND p.id IN ({','.join('?' for _ in item_ids)}) AND c.task_id=(SELECT MAX(c2.task_id) FROM candidates c2 WHERE c2.playlist_item_id=p.id)",  # nosec B608
            (*upgrade_tids, *item_ids),
        ).fetchall()
    }
def recently_searched_ids(conn: sqlite3.Connection) -> set[int]:
    found: set[int] = set()
    for row in conn.execute("SELECT item_ids_json FROM search_tasks WHERE trigger='upgrade' AND datetime(created_at) >= datetime('now', ?)", (f"-{RECENT_DAYS} days",)).fetchall():
        found.update(json_ids(row["item_ids_json"]) or [])
    return found
