"""数据库备份与恢复。"""
from __future__ import annotations
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from ..config import settings
from ..database import close_connections, connect, initialize
from ..migrations import SCHEMA_VERSION
from ..tasks import active_tasks
MANUAL_KEEP, AUTO_KEEP, AUTO_INTERVAL = 10, 7, timedelta(hours=23)
AUTO_PATTERN = re.compile(r"^autolist-auto-\d{8}-\d{6}\.db$")
MANUAL_PATTERN = re.compile(r"^autolist-(?:restore-)?\d{8}-\d{6}\.db$")
DEPLOY_PREFIX = "playlist-autodown.db.bak-"
class BackupError(Exception):
    """备份或恢复无法进行。"""
def _data_dir() -> Path:
    return Path(settings.data_dir)
def _backup_dir() -> Path:
    return _data_dir() / "backups"
def _kind(name: str) -> str | None:
    if AUTO_PATTERN.match(name):
        return "auto"
    if MANUAL_PATTERN.match(name):
        return "manual"
    return "deploy" if name.startswith(DEPLOY_PREFIX) and "/" not in name and not name.endswith(("-wal", "-shm")) else None
def _path(name: str) -> Path:
    if not (kind := _kind(name)):
        raise BackupError("备份不存在")
    path = (_data_dir() if kind == "deploy" else _backup_dir()) / name
    if not path.is_file():
        raise BackupError("备份不存在")
    return path
def _schema_version(path: Path) -> int | None:
    try:
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0) as conn:
            return int(conn.execute("PRAGMA user_version").fetchone()[0])
    except sqlite3.Error:
        return None
def list_backups() -> list[dict[str, Any]]:
    files = (list(_backup_dir().glob("*.db")) if _backup_dir().is_dir() else []) + list(_data_dir().glob(f"{DEPLOY_PREFIX}*"))
    rows = []
    for path in files:
        if (kind := _kind(path.name)) is None or not path.is_file():
            continue
        stat, version = path.stat(), _schema_version(path)
        rows.append({
            "name": path.name, "kind": kind, "size": stat.st_size,
            "created_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(timespec="seconds"),
            "restorable": version is not None and version <= SCHEMA_VERSION,
        })
    return sorted(rows, key=lambda row: row["created_at"], reverse=True)
def _snapshot(prefix: str) -> Path:
    directory = _backup_dir()
    directory.mkdir(parents=True, exist_ok=True)
    moment = datetime.now()
    while (target := directory / f"{prefix}-{moment.strftime('%Y%m%d-%H%M%S')}.db").exists():
        moment += timedelta(seconds=1)
    tmp = directory / f".{target.name}.{os.getpid()}.{time.time_ns()}.tmp"
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        with connect() as source:
            destination = sqlite3.connect(tmp)
            try:
                source.backup(destination)
            finally:
                destination.close()
        tmp.chmod(0o600)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        for suffix in ("-wal", "-shm"):
            tmp.with_name(tmp.name + suffix).unlink(missing_ok=True)
        raise
    for kind, keep in (("manual", MANUAL_KEEP), ("auto", AUTO_KEEP)):
        for stale in sorted((p for p in directory.glob("*.db") if _kind(p.name) == kind), key=lambda p: p.stat().st_mtime, reverse=True)[keep:]:
            stale.unlink(missing_ok=True)
    return target
def auto_backup_due() -> bool:
    if not _backup_dir().is_dir():
        return True
    stamps = [p.stat().st_mtime for p in _backup_dir().glob("*.db") if _kind(p.name) == "auto"]
    return not stamps or datetime.now().timestamp() - max(stamps) >= AUTO_INTERVAL.total_seconds()
def create_auto_backup() -> str:
    return _snapshot("autolist-auto").name
def create_backup() -> str:
    return _snapshot("autolist").name
def delete_backups(names: list[str]) -> int:
    paths = [_path(n) for n in dict.fromkeys(names)]
    for path in paths:
        path.unlink()
        for suffix in ("-wal", "-shm"):
            path.with_name(path.name + suffix).unlink(missing_ok=True)
    return len(paths)
def restore_backup(name: str) -> str:
    path = _path(name)
    with connect() as conn:
        if active_tasks(conn):
            raise BackupError("还有寻片、识别等任务在进行，请等它们结束或取消后再恢复")
    try:
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0) as check:
            if check.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise BackupError("备份文件已损坏，无法恢复")
            version = int(check.execute("PRAGMA user_version").fetchone()[0])
            has_items = check.execute("SELECT 1 FROM sqlite_master WHERE name='playlist_items'").fetchone()
    except sqlite3.Error as exc:
        raise BackupError("备份文件无法读取") from exc
    if not has_items:
        raise BackupError("这不是 AutoList 的数据库备份")
    if version > SCHEMA_VERSION:
        raise BackupError("备份来自更新的版本，当前程序不能恢复")
    safety = _snapshot("autolist-restore")
    close_connections()
    try:
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as source, connect() as live:
            source.backup(live)
    except sqlite3.OperationalError as exc:
        raise BackupError(f"数据库正忙，恢复未执行（已有恢复前备份 {safety.name}），稍后再试") from exc
    close_connections()
    initialize()
    return safety.name
