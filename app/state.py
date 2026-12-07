"""Process-local runtime state (download contexts, locks, caches, scheduler heartbeat)."""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Awaitable, Callable

from .config import settings
from .contexts import CandidateContexts

raw_candidates = CandidateContexts()
scheduler_task: asyncio.Task[None] | None = None
selection_submit_lock = asyncio.Lock()
site_icon_cache: OrderedDict[int, tuple[bytes, str]] = OrderedDict()
AUTH_EXEMPT_PATHS = {"/", "/favicon.ico", "/manifest.webmanifest", "/api/health"}
MAX_SITE_ICONS, MAX_SITE_ICON_BYTES = 128, 8 * 1024 * 1024
MAX_POSTER_ITEMS, MAX_POSTER_BYTES, MAX_DISK_FILES = 800, 64 * 1024 * 1024, 4000
SCHEDULER_HEARTBEAT_TIMEOUT_SECONDS = 180


def _lru_put(cache: OrderedDict[Any, tuple[bytes, str]], key: Any, value: tuple[bytes, str], max_items: int, max_bytes: int) -> None:
    OrderedDict.__setitem__(cache, key, value)
    cache.move_to_end(key)
    total = sum(len(c) for c, _ in cache.values())
    while (len(cache) > max_items or total > max_bytes) and cache:
        _, (c, _) = cache.popitem(last=False)
        total -= len(c)


class PosterCache(OrderedDict):  # type: ignore[type-arg]
    DISK_PRUNE_EVERY = 50

    def __init__(self) -> None:
        super().__init__()
        self._writes = 0

    @staticmethod
    def _path(key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return Path(settings.data_dir) / "cache" / "images" / digest[:2] / digest

    def _disk_read(self, key: str) -> tuple[bytes, str] | None:
        try:
            raw = self._path(key).read_bytes()
        except OSError:
            return None
        head, _, content = raw.partition(b"\n")
        return (content, head.decode("ascii", "ignore")) if content and head else None

    def disk_write(self, key: str, value: tuple[bytes, str]) -> None:
        path = self._path(key)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(value[1].encode("ascii", "ignore") + b"\n" + value[0])
            os.replace(tmp, path)
        except OSError:
            return
        self._writes += 1
        if self._writes % self.DISK_PRUNE_EVERY == 0:
            self._prune_disk()

    def _prune_disk(self) -> None:
        root = Path(settings.data_dir) / "cache" / "images"
        try:
            files = sorted((p for p in root.glob("*/*") if p.is_file() and p.suffix != ".tmp"), key=lambda p: p.stat().st_mtime)
        except OSError:
            return
        for item in files[:max(0, len(files) - MAX_DISK_FILES)]:
            try:
                item.unlink()
            except OSError:
                pass

    def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
        value = super().get(key)
        if value is None:
            value = self._disk_read(key)
            if value is not None:
                self._store(key, value)
        return default if value is None else value

    def __contains__(self, key: object) -> bool:
        return super().__contains__(key) or (isinstance(key, str) and self._path(key).exists())

    def __getitem__(self, key: str) -> tuple[bytes, str]:
        value = self.get(key)
        if value is None:
            raise KeyError(key)
        return value  # type: ignore[no-any-return]

    def _store(self, key: str, value: tuple[bytes, str]) -> None:
        _lru_put(self, key, value, MAX_POSTER_ITEMS, MAX_POSTER_BYTES)


poster_cache = PosterCache()
_fetches: dict[str, asyncio.Future[Any]] = {}


async def fetch_once(key: str, fetch: Callable[[], Awaitable[Any]]) -> Any:
    pending = _fetches.get(key)
    if pending is not None and pending.get_loop() is asyncio.get_running_loop():
        return await asyncio.shield(pending)
    fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    _fetches[key] = fut
    try:
        res = await fetch()
    except BaseException as exc:
        fut.set_exception(exc)
        fut.exception()
        raise
    else:
        fut.set_result(res)
        return res
    finally:
        if _fetches.get(key) is fut:
            del _fetches[key]


scheduler_running = False
scheduler_started_at: str | None = None
scheduler_last_heartbeat_at: str | None = None
scheduler_last_success_at: str | None = None
scheduler_last_error: str | None = None
_scheduler_last_heartbeat_monotonic: float | None = None


def mark_scheduler_started(timestamp: str) -> None:
    global scheduler_running, scheduler_started_at, scheduler_last_error
    scheduler_running, scheduler_started_at, scheduler_last_error = True, timestamp, None


def mark_scheduler_heartbeat(timestamp: str, monotonic_now: float | None = None) -> None:
    global scheduler_running, scheduler_last_heartbeat_at, _scheduler_last_heartbeat_monotonic
    scheduler_running, scheduler_last_heartbeat_at = True, timestamp
    _scheduler_last_heartbeat_monotonic = time.monotonic() if monotonic_now is None else monotonic_now


def mark_scheduler_success(timestamp: str) -> None:
    global scheduler_last_success_at, scheduler_last_error
    scheduler_last_success_at, scheduler_last_error = timestamp, None


def mark_scheduler_error(message: str) -> None:
    global scheduler_last_error
    from .security import sanitize_sensitive_text

    scheduler_last_error = sanitize_sensitive_text(message, 500)


def mark_scheduler_stopped() -> None:
    global scheduler_running
    scheduler_running = False


def scheduler_health(monotonic_now: float | None = None) -> dict[str, Any]:
    now = time.monotonic() if monotonic_now is None else monotonic_now
    age = max(0.0, now - _scheduler_last_heartbeat_monotonic) if _scheduler_last_heartbeat_monotonic is not None else None
    if not scheduler_running:
        status, ok = "stopped", False
    elif age is None:
        status, ok = "starting", True
    elif scheduler_last_error:
        status, ok = "degraded", False
    elif age > SCHEDULER_HEARTBEAT_TIMEOUT_SECONDS:
        status, ok = "stale", False
    else:
        status, ok = "ok", True
    return {
        "ok": ok, "status": status, "running": scheduler_running, "started_at": scheduler_started_at,
        "last_heartbeat_at": scheduler_last_heartbeat_at, "last_success_at": scheduler_last_success_at,
        "last_error": scheduler_last_error, "last_heartbeat_age_seconds": round(age, 3) if age is not None else None,
    }


def remember_raw_candidate(candidate_id: str, value: dict[str, Any]) -> None:
    raw_candidates[candidate_id] = value


def forget_raw_candidate(candidate_id: str) -> None:
    raw_candidates.pop(candidate_id, None)


def prune_raw_candidates() -> None:
    raw_candidates.prune()


def remember_site_icon(site_id: int, value: tuple[bytes, str]) -> None:
    _lru_put(site_icon_cache, site_id, value, MAX_SITE_ICONS, MAX_SITE_ICON_BYTES)


def remember_poster(cache_key: str, value: tuple[bytes, str]) -> None:
    poster_cache._store(cache_key, value)
    poster_cache.disk_write(cache_key, value)


last_cookie_sync: dict[str, Any] = {}
