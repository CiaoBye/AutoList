"""Transmission 下载列表短时缓存与实时读取。"""
from __future__ import annotations
import asyncio
import time as _time
from typing import Any
from ..clients import TransmissionClient
_transmission_snapshot_cache: dict[int, tuple[float, list[dict[str, Any]], str]] = {}
_last_good_downloads: tuple[float, list[dict[str, Any]]] | None = None
TRANSMISSION_SNAPSHOT_TTL_SECONDS, TRANSMISSION_READ_TIMEOUT_SECONDS, TRANSMISSION_STALE_SECONDS = 10, 15, 300
def invalidate_downloads_snapshot() -> None:
    _transmission_snapshot_cache.clear()
def _recent_downloads(max_age: float) -> list[dict[str, Any]] | None:
    return _last_good_downloads[1] if _last_good_downloads is not None and _time.monotonic() - _last_good_downloads[0] <= max_age else None
async def _read_downloads(timeout: float) -> list[dict[str, Any]]:
    global _last_good_downloads
    torrents = await asyncio.wait_for(TransmissionClient().current_downloads(), timeout=timeout)
    _last_good_downloads = (_time.monotonic(), torrents)
    return torrents
async def fetch_downloads_now() -> list[dict[str, Any]]:
    torrents = await _read_downloads(TRANSMISSION_READ_TIMEOUT_SECONDS)
    _transmission_snapshot_cache[0] = (_time.monotonic(), torrents, "known_present" if torrents else "known_empty")
    return torrents
async def downloads_for_submit() -> list[dict[str, Any]]:
    last_error: Exception | None = None
    for timeout in (TRANSMISSION_READ_TIMEOUT_SECONDS, TRANSMISSION_READ_TIMEOUT_SECONDS * 2):
        try:
            return await _read_downloads(timeout)
        except Exception as exc:
            last_error = exc
    raise RuntimeError("无法读取 Transmission 的下载列表") from last_error
async def _current_downloads_cached(force: bool = False) -> tuple[list[dict[str, Any]], str]:
    cached = _transmission_snapshot_cache.get(0)
    if not force and cached is not None and _time.monotonic() - cached[0] < TRANSMISSION_SNAPSHOT_TTL_SECONDS:
        return cached[1], cached[2]
    try:
        torrents = await _read_downloads(TRANSMISSION_READ_TIMEOUT_SECONDS)
        state = "known_present" if torrents else "known_empty"
    except Exception:
        recent = _recent_downloads(TRANSMISSION_STALE_SECONDS)
        torrents, state = (recent, "known_present" if recent else "known_empty") if recent is not None else ([], "unknown")
    _transmission_snapshot_cache[0] = (_time.monotonic(), torrents, state)
    return torrents, state
