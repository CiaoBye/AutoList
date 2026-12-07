"""统一同步的事件入口：接收 MoviePilot、Transmission、Emby 主动推送的事件。"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs

from ..config import save_runtime_settings, settings
from ..database import connect
from ..logs import event_logger
from ..queries import downloads as download_queries
from ..queries import films as film_queries
from ..security import safe_error, token_matches
from ..util import media_kind, to_int, utc_now
from . import sync
from .library import recheck_library_states

SOURCES = ("moviepilot", "transmission", "emby")
HASH_PATTERN = re.compile(r"[0-9a-f]{40}")
EVENT_DEBOUNCE_SECONDS = 3.0
TOKEN_FAILURE_WINDOW_SECONDS = 60
TOKEN_FAILURE_LIMIT = 10
RECENT_LIMIT = 20
MOVIEPILOT_KINDS = {
    "download.added": "added",
    "download.deleted": "removed",
    "transfer.complete": "organized",
    "transfer.failed": "organize_failed",
}


@dataclass
class Hint:
    source: str
    kind: str
    hash: str | None = None
    tmdb_id: int | None = None
    keys: list[str] | None = None
    media_type: str | None = None


_failures: dict[str, list[float]] = {}
_pending: asyncio.Task[None] | None = None
_emby_pending: set[int] = set()
_emby_drain: asyncio.Task[None] | None = None


def sync_token() -> str:
    if not settings.sync_token:
        save_runtime_settings({"sync_token": secrets.token_urlsafe(24)})
    return settings.sync_token


def reset_token() -> str:
    save_runtime_settings({"sync_token": secrets.token_urlsafe(24)})
    _failures.clear()
    return settings.sync_token


def authorized(provided: str | None, client_ip: str) -> bool:
    sync_token()
    now = time.monotonic()
    failures = [s for s in _failures.get(client_ip, []) if now - s < TOKEN_FAILURE_WINDOW_SECONDS]
    if len(failures) >= TOKEN_FAILURE_LIMIT:
        _failures[client_ip] = failures
        return False
    if token_matches(provided, settings.sync_token):
        return True
    failures.append(now)
    _failures[client_ip] = failures
    return False


def _body(raw: bytes, query: dict[str, str]) -> dict[str, Any]:
    data: dict[str, Any] = dict(query)
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return data
    try:
        parsed = json.loads(text)
    except ValueError:
        data.update({k: vs[0] for k, vs in parse_qs(text).items() if vs})
        return data
    if isinstance(parsed, dict):
        data.update(parsed)
    return data


def _find(node: Any, names: tuple[str, ...], depth: int = 0) -> Any:
    if depth > 6:
        return None
    if isinstance(node, dict):
        for name in names:
            if node.get(name) not in (None, "", 0):
                return node[name]
        values = node.values()
    elif isinstance(node, list):
        values = node[:20]
    else:
        return None
    for value in values:
        if (found := _find(value, names, depth + 1)) is not None:
            return found
    return None


def _hash(value: Any) -> str | None:
    text = str(value or "").strip().casefold()
    return text if HASH_PATTERN.fullmatch(text) else None


def parse(source: str, raw: bytes, query: dict[str, str]) -> Hint | None:
    data = _body(raw, query)
    if source == "moviepilot":
        kind = MOVIEPILOT_KINDS.get(str(data.get("type") or ""))
        if not kind:
            return None
        payload = data.get("data") if isinstance(data.get("data"), dict) else {}
        media = _find(payload, ("mediainfo", "media_info"))
        return Hint(
            source, kind, _hash(payload.get("download_hash") or payload.get("hash")),
            to_int(_find(media, ("tmdb_id",))) or None if isinstance(media, dict) else None,
            sorted(payload)[:12], media_kind(_find(media, ("type", "media_type"))) if isinstance(media, dict) else None,
        )
    if source == "transmission":
        kind = {"added": "added", "done": "done"}.get(str(data.get("event") or "").strip().casefold())
        return Hint(source, kind, _hash(data.get("hash"))) if kind else None
    if source == "emby":
        event = str(data.get("Event") or data.get("event") or "").strip().casefold()
        item = data.get("Item") if isinstance(data.get("Item"), dict) else {}
        if event not in {"library.new", "item.added"} or str(item.get("Type") or "Movie") != "Movie":
            return None
        providers = item.get("ProviderIds") if isinstance(item.get("ProviderIds"), dict) else {}
        tmdb = next((v for k, v in providers.items() if str(k).casefold() == "tmdb"), None)
        return Hint(source, "library_new", None, to_int(tmdb) or None)
    return None


def _record(hint: Hint) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO sync_events(source,kind,hash,tmdb_id,fields_json,received_at) VALUES(?,?,?,?,?,?)",
            (hint.source, hint.kind, hint.hash[:8] if hint.hash else None, hint.tmdb_id, json.dumps(hint.keys) if hint.keys else None, utc_now()),
        )


async def _drain_emby() -> None:
    await asyncio.sleep(EVENT_DEBOUNCE_SECONDS)
    while _emby_pending:
        tmdb_ids = sorted(_emby_pending)
        _emby_pending.clear()
        with connect() as conn:
            ids = sorted({iid for tid in tmdb_ids for iid in film_queries.item_ids_by_tmdb(conn, tid)})
        try:
            await recheck_library_states(ids)
        except Exception as exc:
            event_logger().warning("sync_event_failed", extra={"error": safe_error(exc)})


def _after_emby(tmdb_id: int) -> None:
    global _emby_drain
    _emby_pending.add(tmdb_id)
    if _emby_drain is None or _emby_drain.done():
        _emby_drain = asyncio.get_running_loop().create_task(_drain_emby())
        sync._background.add(_emby_drain)
        _emby_drain.add_done_callback(sync._background.discard)


async def _after_delay() -> None:
    await asyncio.sleep(EVENT_DEBOUNCE_SECONDS)
    if sync.running():
        await sync.wait()
    await sync.reconcile()


def _schedule_sync() -> None:
    global _pending
    if _pending is not None and not _pending.done():
        return

    async def run() -> None:
        try:
            await _after_delay()
        except Exception as exc:
            event_logger().warning("sync_event_failed", extra={"error": safe_error(exc)})

    _pending = asyncio.get_running_loop().create_task(run())


def handle(hint: Hint) -> None:
    _record(hint)
    if hint.source == "moviepilot" and hint.hash and hint.tmdb_id and hint.kind in {"added", "organized"}:
        with connect() as conn:
            download_queries.remember_torrent_media(
                conn, hint.hash, title=None, year=None, tmdb_id=hint.tmdb_id, poster_path=None, source="moviepilot", media_type=hint.media_type,
            )
    if hint.source == "emby" and hint.tmdb_id:
        _after_emby(hint.tmdb_id)
        return
    _schedule_sync()


def stats() -> dict[str, Any]:
    with connect() as conn:
        rows = conn.execute("SELECT source,COUNT(*) AS count,MAX(received_at) AS last_at FROM sync_events GROUP BY source").fetchall()
        recent = conn.execute("SELECT received_at,source,kind,hash,tmdb_id,fields_json FROM sync_events ORDER BY id DESC LIMIT ?", (RECENT_LIMIT,)).fetchall()
        last_kind = {
            r["source"]: r["kind"] for r in conn.execute("SELECT source,kind FROM sync_events WHERE id IN (SELECT MAX(id) FROM sync_events GROUP BY source)").fetchall()
        }
    by_source = {r["source"]: r for r in rows}
    return {
        "events": {
            s: {"count": to_int(by_source[s]["count"]) if s in by_source else 0, "last_at": by_source[s]["last_at"] if s in by_source else None, "last_kind": last_kind.get(s)}
            for s in SOURCES
        },
        "recent": [
            {"at": r["received_at"], "source": r["source"], "kind": r["kind"], "hash": r["hash"], "tmdb_id": r["tmdb_id"], "fields": json.loads(r["fields_json"]) if r["fields_json"] else None}
            for r in recent
        ],
    }
