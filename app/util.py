"""Shared helpers used by routes and services."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from .security import sanitize_sensitive_text

_SERIES_NAME = re.compile(r"(?<![A-Za-z0-9])(?:S\d{1,2}(?:[-~.]?(?:E\d{1,3}|S?\d{1,2}))?|Season[ ._-]?\d+|E\d{2,3}[-~]E?\d{2,3})(?![A-Za-z0-9])|第[一二三四五六七八九十\d]{1,3}季|全\d{1,3}集", re.I)
_BLOCKED_KEYS = re.compile(r"(?:magnet|enclosure|download|url|uri|cookie|passkey|token|authorization|api.?key|header|password|passwd|secret)", re.I)
SITE_TIMEZONE = timezone(timedelta(hours=8))


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def rows_to_dicts(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


def media_kind(value: Any) -> str | None:
    text = str(value or "").strip().casefold()
    if not text:
        return None
    if "电视剧" in text or text.endswith("tv") or text in {"tv", "series", "show"}:
        return "tv"
    return "movie" if ("电影" in text or "movie" in text) else None


def looks_like_series(name: Any) -> bool:
    return bool(_SERIES_NAME.search(str(name or "")))


def to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def to_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def secret_free(value: Any) -> Any:
    if isinstance(value, str):
        s = re.sub(r"(?i)magnet:\?[^\s<>\"']+", "[redacted]", sanitize_sensitive_text(value))
        return re.sub(r"(?i)https?://[^\s<>\"']+", "[redacted]", s)
    if isinstance(value, list):
        return [secret_free(i) for i in value]
    if isinstance(value, tuple):
        return tuple(secret_free(i) for i in value)
    return {k: secret_free(v) for k, v in value.items() if not _BLOCKED_KEYS.search(str(k))} if isinstance(value, dict) else value


def raster_image_media_type(content: bytes) -> str | None:
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        return "image/webp"
    return "image/x-icon" if content.startswith(b"\x00\x00\x01\x00") else None


def first_value(data: dict[str, Any], names: tuple[str, ...], default: Any = None) -> Any:
    return next((data[n] for n in names if data.get(n) not in (None, "")), default)


def resource_fingerprint(title: str, size: int | None = None) -> str:
    norm = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", re.sub(r"\b(?:free|2x|50%|30%)\b", "", title.lower()))
    return f"{norm}:{round(to_int(size) / (64 * 1024 * 1024)) if size else 0}"


def volume_factor_value(value: Any) -> float:
    if value is None:
        return 1.0
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().lower()
    if text in ("free", "免费", "freeleech"):
        return 0.0
    try:
        return float(text[:-1]) / 100 if text.endswith("%") else float(text)
    except ValueError:
        return 1.0


def json_ids(raw: Any) -> list[int] | None:
    try:
        values = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return None
    return [to_int(v) for v in values] if isinstance(values, list) else None


def promotion_expired(until: Any) -> bool:
    try:
        return datetime.strptime(str(until).strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=SITE_TIMEZONE) <= datetime.now(timezone.utc)
    except (TypeError, ValueError):
        return False
