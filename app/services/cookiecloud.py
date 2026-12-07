"""从 CookieCloud 服务器拉取站点 Cookie。"""
from __future__ import annotations
import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar
import httpx
from fastapi import HTTPException
from ..config import settings
from ..cookiecloud import cookie_groups, decrypt_cookiecloud
from ..database import connect
from ..logs import event_logger
from ..outbound import safe_request
from ..queries.sites import get_site
from ..schemas import COOKIECLOUD_KEY_PATTERN
from ..security import safe_error
from ..sites.errors import CookieExpired
EXPIRED_REFRESH_COOLDOWN_SECONDS = 120
FAILURE_BACKOFF_MINUTES = (1, 5, 15, 30, 60)
T = TypeVar("T")
_pull_lock = asyncio.Lock()
_last_pull_monotonic: float | None = None
_failures = 0
_retry_after: float | None = None
def cookiecloud_key_valid() -> bool:
    return bool(re.fullmatch(COOKIECLOUD_KEY_PATTERN, (settings.cookiecloud_key or "").strip()))
def cookiecloud_configured() -> bool:
    return bool(settings.cookiecloud_url and settings.cookiecloud_password and cookiecloud_key_valid())
def pull_interval_minutes() -> int:
    return max(0, int(settings.cookiecloud_interval_minutes))
def pull_due() -> bool:
    minutes = pull_interval_minutes()
    if minutes <= 0 or (_retry_after is not None and time.monotonic() < _retry_after):
        return False
    return _last_pull_monotonic is None or time.monotonic() - _last_pull_monotonic >= minutes * 60
def reset_pull_clock() -> None:
    global _last_pull_monotonic, _failures, _retry_after
    _last_pull_monotonic, _failures, _retry_after = None, 0, None
def failure_count() -> int:
    return _failures
def retry_in_minutes() -> int | None:
    return None if _retry_after is None else max(0, round((_retry_after - time.monotonic()) / 60))
def record_pull_failure() -> tuple[int, int]:
    global _failures, _retry_after
    _failures += 1
    delay = FAILURE_BACKOFF_MINUTES[min(_failures, len(FAILURE_BACKOFF_MINUTES)) - 1]
    _retry_after = time.monotonic() + delay * 60
    return _failures, delay
def should_log_failure(count: int) -> bool:
    return count in (1, 3, 6) or (count > 6 and count % 24 == 0)
def _reason(exc: Exception, key: str) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"服务器返回 HTTP {exc.response.status_code}"
    text = safe_error(exc)
    return text.replace(key, "***") if key else text
async def fetch_cookiecloud() -> dict[str, Any]:
    if not cookiecloud_configured():
        raise HTTPException(422, "请先在馆务中填写 CookieCloud 服务器地址、用户 KEY 与端对端加密密码")
    uuid_value, server = settings.cookiecloud_key.strip(), settings.cookiecloud_url.strip().rstrip("/")
    candidates = [f"{server}/get/{uuid_value}"] if server.endswith("/cookiecloud") else [f"{server}/get/{uuid_value}", f"{server}/cookiecloud/get/{uuid_value}"]
    last_error, data = None, None
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
        for url in candidates:
            try:
                resp = await safe_request(client, "GET", url, label="CookieCloud 服务器", allow_private=True)
                if resp.status_code == 404:
                    continue
                resp.raise_for_status()
                body = resp.json()
                if isinstance(body, dict) and body.get("encrypted"):
                    data = body
                    break
            except Exception as exc:
                last_error = exc
    if data is None:
        reason = _reason(last_error, uuid_value) if last_error else "未从服务器获取到有效 Cookie 密文，请确认服务器地址、用户 KEY 与端对端密码正确"
        raise HTTPException(502, f"拉取 CookieCloud 失败：{reason}")
    try:
        return decrypt_cookiecloud(uuid_value, settings.cookiecloud_password, data["encrypted"], data.get("crypto_type", "legacy"))
    except Exception as exc:
        raise HTTPException(422, f"CookieCloud 解密失败：{_reason(exc, uuid_value)}") from exc
async def pull_cookiecloud(origin: str, site_id: int | None = None) -> dict[str, Any]:
    async with _pull_lock:
        return await _pull_unlocked(origin, site_id)
async def refresh_expired_cookie(site: dict[str, Any]) -> bool:
    if not cookiecloud_configured() or not site.get("id"):
        return False
    stale = str(site.get("cookie") or "")
    async with _pull_lock:
        if _last_pull_monotonic is None or time.monotonic() - _last_pull_monotonic >= EXPIRED_REFRESH_COOLDOWN_SECONDS:
            try:
                applied = await _pull_unlocked("expired")
            except Exception as exc:
                event_logger().warning("cookiecloud_expired_refresh_failed", extra={"site": str(site.get("name") or ""), "error": safe_error(exc)})
                return False
            event_logger().info("cookiecloud_expired_refreshed", extra={"site": str(site.get("name") or ""), "total": len(applied["updated"]), "detail": f"【{site.get('name')}】Cookie 已失效，已重新拉取 CookieCloud，更新 {len(applied['updated'])} 个站点"})
    with connect() as conn:
        row = get_site(conn, int(site["id"]))
    fresh = str(row["cookie"] or "") if row else ""
    if not fresh or fresh == stale:
        return False
    site["cookie"] = fresh
    return True
async def _pull_unlocked(origin: str, site_id: int | None = None) -> dict[str, Any]:
    global _last_pull_monotonic, _failures, _retry_after
    from .sites import apply_cookie_groups
    payload = await fetch_cookiecloud()
    _last_pull_monotonic, _failures, _retry_after = time.monotonic(), 0, None
    return apply_cookie_groups(cookie_groups(payload), site_id, origin=origin)
async def with_cookie_refresh(site: dict[str, Any], operation: Callable[[dict[str, Any]], Awaitable[T]]) -> T:
    try:
        return await operation(site)
    except CookieExpired:
        if not await refresh_expired_cookie(site):
            raise
        return await operation(site)
