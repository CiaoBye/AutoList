"""后台任务的统一框架：寻片、识别、Emby 状态刷新与新片处理。"""
from __future__ import annotations
import asyncio
import sqlite3
from collections.abc import Coroutine
from dataclasses import dataclass, field
from typing import Any
from .util import utc_now
ACTIVE_STATUSES = ("queued", "running")
@dataclass(eq=False)
class TaskKind:
    key: str
    table: str
    label: str
    limit: int
    interrupt_on_restart: tuple[str, ...] = ACTIVE_STATUSES
    running: dict[int, asyncio.Task[None]] = field(default_factory=dict)
    def active_count(self) -> int:
        return sum(1 for task in self.running.values() if task and not task.done())
    def capacity_error(self, active: int | None = None) -> str | None:
        count = self.active_count() if active is None else active
        return f"已有 {count} 个{self.label}任务在运行，请稍后再试" if count >= self.limit else None
    def start(self, task_id: int, work: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(work)
        self.running[task_id] = task
        task.add_done_callback(lambda finished, key=task_id: self._forget(key, finished))
        return task
    def _forget(self, task_id: int, task: asyncio.Task[None]) -> None:
        if self.running.get(task_id) is task:
            del self.running[task_id]
    def is_running(self, task_id: int) -> bool:
        task = self.running.get(task_id)
        return bool(task and not task.done())
    async def cancel(self, task_id: int) -> bool:
        task = self.running.get(task_id)
        if not task or task.done():
            return False
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return True
SEARCH = TaskKind("search", "search_tasks", "寻片", 3)
RECOGNITION = TaskKind("recognition", "recognition_tasks", "识别", 2)
LIBRARY = TaskKind("library", "library_scan_tasks", "Emby 状态刷新", 2)
AUTOMATION = TaskKind("automation", "automation_runs", "新片处理", 2, interrupt_on_restart=("running",))
KINDS: tuple[TaskKind, ...] = (SEARCH, RECOGNITION, LIBRARY, AUTOMATION)
def update_task_row(table: str, allowed: set[str], task_id: int, error_label: str, **values: Any) -> None:
    """统一的白名单任务行更新器（四类任务共用）。"""
    if not set(values).issubset(allowed):
        raise ValueError(error_label)
    values["updated_at"] = utc_now()
    assignments = ", ".join(f"{k}=?" for k in values)
    from .database import connect
    with connect() as conn:
        conn.execute(f"UPDATE {table} SET {assignments} WHERE id=?", (*values.values(), task_id))  # nosec B608
def recover_after_restart(conn: sqlite3.Connection) -> None:
    now = utc_now()
    for kind in KINDS:
        marks = ",".join("?" for _ in kind.interrupt_on_restart)
        conn.execute(f"UPDATE {kind.table} SET status='interrupted', updated_at=? WHERE status IN ({marks})", (now, *kind.interrupt_on_restart))  # nosec B608
def active_playlist_task(conn: sqlite3.Connection, playlist_id: int) -> TaskKind | None:
    for kind in KINDS:
        if conn.execute(f"SELECT 1 FROM {kind.table} WHERE playlist_id=? AND status IN ('queued','running') LIMIT 1", (playlist_id,)).fetchone():  # nosec B608
            return kind
    return None
def collect_playlist_tasks(conn: sqlite3.Connection, playlist_id: int) -> list[asyncio.Task[None]]:
    pending: list[asyncio.Task[None]] = []
    for kind in KINDS:
        for row in conn.execute(f"SELECT id FROM {kind.table} WHERE playlist_id=? AND status IN ('queued','running')", (playlist_id,)).fetchall():  # nosec B608
            task = kind.running.get(int(row["id"]))
            if task and not task.done():
                task.cancel()
                pending.append(task)
    return pending
async def cancel_playlist_tasks(playlist_id: int) -> None:
    from .database import connect
    with connect() as conn:
        pending = collect_playlist_tasks(conn, playlist_id)
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
def active_tasks(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    extra = {"search": ",t.trigger", "automation": ",t.stage"}
    return [
        {"kind": kind.key, **dict(row)}
        for kind in KINDS
        for row in conn.execute(
            f"SELECT t.id,t.status,t.total,t.completed{extra.get(kind.key, '')},t.playlist_id,p.name AS playlist_name "
            f"FROM {kind.table} t JOIN playlists p ON p.id=t.playlist_id WHERE t.status IN ('queued','running') ORDER BY t.id"  # nosec B608
        ).fetchall()
    ]
