"""Site adapter selection and connection helpers."""
from __future__ import annotations
import asyncio
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse
import httpx
from .. import state
from ..clients import MTeamClient, NexusPHPClient, RSSClient, TorznabClient
from ..config import APP_VERSION, settings
from ..cookiecloud import cookie_for_host
from ..database import connect
from ..logs import event_logger
from ..outbound import safe_request, validate_outbound_url
from ..security import safe_error, sanitize_sensitive_text
from ..sites import profile_for
from ..util import to_int, utc_now
from .cookiecloud import cookiecloud_configured, pull_cookiecloud, with_cookie_refresh
from .site_pause import resume_after_check
SITE_STATS_SUCCESS_TTL = timedelta(hours=6)
SITE_STATS_FAILURE_TTL = timedelta(hours=1)
SLOW_SITE_THRESHOLD_MS = 3000
_retest_tasks: set[asyncio.Task[Any]] = set()
def friendly_site_error(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code in {401, 403}:
            return f"站点拒绝访问（HTTP {code}），请检查 Cookie、API Key 或 User-Agent"
        if code == 404:
            return "站点页面不存在（HTTP 404），请检查站点地址或站点协议"
        if code == 429:
            return "站点请求过于频繁（HTTP 429），请稍后重试"
        return f"站点返回 HTTP {code}，请稍后重试"
    if isinstance(exc, httpx.TimeoutException):
        return "站点响应超时，请稍后重试"
    if isinstance(exc, httpx.NetworkError):
        return "无法连接站点，请检查地址、代理与网络"
    return safe_error(exc)
def resolve_site_adapter(base_url: str, rss_url: str = "", cookie: str = "", from_moviepilot: bool = False) -> str:
    low = base_url.lower()
    if "m-team" in low or "mteam" in low:
        return "mteam"
    if any(k in low for k in ("torznab", "api?t=", "t=caps")):
        return "torznab"
    if from_moviepilot or cookie.strip() or not rss_url.strip():
        return "nexusphp"
    return "rss"
async def test_site_config(site: dict[str, Any]) -> dict[str, Any]:
    started = time.monotonic()
    try:
        adapter = site["adapter"]
        if adapter == "mteam":
            result = await MTeamClient().check(site)
        elif adapter == "nexusphp":
            result = await with_cookie_refresh(site, NexusPHPClient().check)
        elif adapter == "rss":
            result = await RSSClient().check(site)
        else:
            torrents = await TorznabClient().search(site, "AutoListConnectionProbe")
            result = {"ok": True, "message": f"Torznab 可用，探测返回 {len(torrents)} 条"}
        duration_ms = max(0, int((time.monotonic() - started) * 1000))
        if not isinstance(result, dict) or result.get("ok") is not True:
            status = "error"
            message = sanitize_sensitive_text(result.get("message") if isinstance(result, dict) else "站点检测返回格式无效") or "站点连接失败"
        elif result.get("empty"):
            status, message = "empty", sanitize_sensitive_text(result.get("message") or "登录正常，但搜索没有解析到结果")
        else:
            status = "slow" if duration_ms >= SLOW_SITE_THRESHOLD_MS else "ok"
            message = sanitize_sensitive_text(result.get("message") or ("连接正常，但响应较慢" if status == "slow" else "连接正常"))
    except Exception as exc:
        duration_ms = max(0, int((time.monotonic() - started) * 1000))
        status, message = "error", friendly_site_error(exc)
    with connect() as conn:
        conn.execute(
            "UPDATE pt_sites SET last_status=?,last_message=?,last_duration_ms=?,last_tested_at=? WHERE id=?",
            (status, message[:500], duration_ms, utc_now(), site["id"]),
        )
        if status in {"ok", "slow"} and site.get("id"):
            resume_after_check(conn, to_int(site["id"]), str(site["name"]))
    return {"id": site["id"], "name": site["name"], "ok": status in {"ok", "slow"}, "status": status, "duration_ms": duration_ms, "message": message}
def apply_cookie_groups(groups: dict[str, str], site_id: int | None = None, origin: str = "manual") -> dict[str, Any]:
    updated_ids, updated, unchanged, missing = [], [], [], []
    with connect() as conn:
        sql = "SELECT id,name,base_url,adapter,cookie,cookie_source FROM pt_sites"
        rows = conn.execute(f"{sql} WHERE id=?" if site_id is not None else f"{sql} ORDER BY id", (site_id,) if site_id is not None else ()).fetchall()
        for row in rows:
            match = cookie_for_host(groups, urlparse(str(row["base_url"])).hostname or "")
            if not match:
                missing.append(str(row["name"]))
                continue
            adapter = "nexusphp" if row["adapter"] == "rss" else row["adapter"]
            if match[1] == str(row["cookie"] or "") and adapter == row["adapter"]:
                unchanged.append(str(row["name"]))
                if row["cookie_source"] != "cookiecloud":
                    conn.execute("UPDATE pt_sites SET cookie_source='cookiecloud',cookie_updated_at=COALESCE(cookie_updated_at,?) WHERE id=?", (utc_now(), row["id"]))
                continue
            conn.execute(
                "UPDATE pt_sites SET cookie=?,adapter=?,migration_note=NULL,account_stats_checked_at=NULL,account_stats_error=NULL,"
                "cookie_updated_at=?,cookie_source='cookiecloud' WHERE id=?",
                (match[1], adapter, utc_now(), row["id"]),
            )
            updated.append(str(row["name"]))
            updated_ids.append(int(row["id"]))
    if site_id is None:
        state.last_cookie_sync.clear()
        state.last_cookie_sync.update({"at": utc_now(), "origin": origin, "updated": updated, "unchanged": len(unchanged), "missing": missing})
    schedule_site_retests(updated_ids)
    return {"updated": updated, "unchanged": unchanged, "missing": missing}
def schedule_site_retests(site_ids: list[int]) -> None:
    if not site_ids:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    async def run() -> None:
        for site_id in site_ids:
            with connect() as conn:
                row = conn.execute("SELECT * FROM pt_sites WHERE id=?", (site_id,)).fetchone()
            if row and row["enabled"]:
                await test_site_config(dict(row))
    task = loop.create_task(run())
    _retest_tasks.add(task)
    task.add_done_callback(_retest_tasks.discard)
def _stats_refresh_due(site: dict[str, Any], now: datetime) -> bool:
    checked = str(site.get("account_stats_checked_at") or "")
    if not checked:
        return True
    try:
        checked_at = datetime.fromisoformat(checked.replace("Z", "+00:00"))
        checked_at = checked_at.replace(tzinfo=timezone.utc) if checked_at.tzinfo is None else checked_at
    except ValueError:
        return True
    return now - checked_at >= (SITE_STATS_FAILURE_TTL if site.get("account_stats_error") else SITE_STATS_SUCCESS_TTL)
async def refresh_site_account_stats(site: dict[str, Any]) -> dict[str, Any]:
    checked_at = utc_now()
    try:
        if site["adapter"] == "mteam":
            if not str(site.get("api_key") or "").strip():
                raise RuntimeError("未配置 M-Team API Key，暂不读取账户统计")
            stats = await MTeamClient().account_stats(site)
        elif site["adapter"] == "nexusphp":
            if not str(site.get("cookie") or "").strip():
                raise RuntimeError("未配置 Cookie，暂不读取账户统计")
            stats = await NexusPHPClient().account_stats(site)
        else:
            raise RuntimeError("RSS/Torznab 协议不提供站点账户统计")
        error = None
    except Exception as exc:
        stats, error = {}, friendly_site_error(exc)
    with connect() as conn:
        if error:
            conn.execute("UPDATE pt_sites SET account_stats_checked_at=?,account_stats_error=? WHERE id=?", (checked_at, error[:500], site["id"]))
        else:
            conn.execute(
                "UPDATE pt_sites SET account_uploaded=?,account_downloaded=?,account_ratio=?,account_bonus=?,account_seeding=?,"
                "account_stats_checked_at=?,account_stats_error=NULL WHERE id=?",
                (stats.get("uploaded"), stats.get("downloaded"), stats.get("ratio"), stats.get("bonus"), stats.get("seeding"), checked_at, site["id"]),
            )
    return {"id": int(site["id"]), "ok": not error, "error": error, **stats}
async def refresh_stale_site_account_stats(limit: int = 2) -> list[dict[str, Any]]:
    with connect() as conn:
        sites = [dict(r) for r in conn.execute("SELECT * FROM pt_sites WHERE enabled=1 ORDER BY account_stats_checked_at IS NOT NULL,account_stats_checked_at,id").fetchall()]
    now = datetime.now(timezone.utc)
    return [await refresh_site_account_stats(s) for s in [s for s in sites if _stats_refresh_due(s, now)][:max(1, min(limit, 4))]]
async def fetch_moviepilot_sites() -> list[dict[str, Any]]:
    if not settings.mp_base_url or not settings.mp_api_key:
        return []
    async with httpx.AsyncClient(base_url=settings.mp_base_url, timeout=settings.mp_timeout_seconds, follow_redirects=False) as client:
        response = await safe_request(client, "GET", "/api/v1/site/", headers={"X-API-KEY": settings.mp_api_key}, label="MoviePilot 地址", allow_private=True)
        response.raise_for_status()
        data = response.json()
        return data["data"] if isinstance(data, dict) and isinstance(data.get("data"), list) else []
async def sync_sites_from_moviepilot() -> dict[str, Any]:
    raw_sites = await fetch_moviepilot_sites()
    if not raw_sites:
        return {"ok": False, "total": 0, "sites": [], "cookiecloud_updated": 0, "message": "未从 MoviePilot 获取到任何站点配置"}
    name_counts: dict[str, int] = {}
    for s in raw_sites:
        n = str(s.get("name") or "").strip()
        name_counts[n] = name_counts.get(n, 0) + 1
    synced, skipped = [], []
    with connect() as conn:
        existing_rows = conn.execute("SELECT id, name, base_url, cookie, rss_url FROM pt_sites").fetchall()
        by_host = {str(urlparse(str(r["base_url"] or "")).hostname or "").lower(): r for r in existing_rows}
        by_name = {str(r["name"]): r for r in existing_rows}
        for s in raw_sites:
            raw_name, raw_url = str(s.get("name") or "").strip() or "未命名站点", str(s.get("url") or "").strip()
            if not raw_url:
                continue
            try:
                raw_url = validate_outbound_url(raw_url, label=f"站点 {raw_name} 地址", allow_private=True).rstrip("/")
            except ValueError:
                skipped.append(f"{raw_name}（地址无效）")
                continue
            host, rss_url = str(urlparse(raw_url).hostname or "").lower(), str(s.get("rss") or "").strip()
            if rss_url:
                try:
                    rss_url = validate_outbound_url(rss_url, label=f"站点 {raw_name} RSS", allow_private=True)
                except ValueError:
                    rss_url = ""
            cookie, api_key, ua = str(s.get("cookie") or "").strip(), str(s.get("apikey") or "").strip(), str(s.get("ua") or "").strip()
            priority, timeout = max(1, min(to_int(s.get("pri") or 100), 999)), max(30, min(to_int(s.get("timeout") or 30), 60))
            mp_proxy = to_int(bool(s.get("proxy"))) if "proxy" in s and s.get("proxy") is not None else None
            site_name = f"{raw_name} ({host})" if name_counts.get(raw_name, 0) > 1 and host else raw_name
            existing = by_host.get(host) or by_name.get(site_name) or by_name.get(raw_name)
            if existing:
                adapter = resolve_site_adapter(raw_url, rss_url or str(existing["rss_url"] or ""), cookie=cookie or str(existing["cookie"] or ""), from_moviepilot=True)
                conn.execute(
                    "UPDATE pt_sites SET adapter=?,base_url=?,rss_url=CASE WHEN ? != '' THEN ? ELSE rss_url END,"
                    "cookie_updated_at=CASE WHEN ? != '' AND ? != COALESCE(cookie, '') THEN ? ELSE cookie_updated_at END,"
                    "cookie_source=CASE WHEN ? != '' AND ? != COALESCE(cookie, '') THEN 'moviepilot' ELSE cookie_source END,"
                    "cookie=CASE WHEN ? != '' THEN ? ELSE cookie END,api_key=CASE WHEN ? != '' AND COALESCE(api_key, '') = '' THEN ? ELSE api_key END,"
                    "user_agent=CASE WHEN COALESCE(user_agent, '') = '' THEN ? ELSE user_agent END,"
                    "proxy=COALESCE(?, proxy) WHERE id=?",
                    (adapter, raw_url, rss_url, rss_url, cookie, cookie, utc_now(), cookie, cookie, cookie, cookie, api_key, api_key, ua, mp_proxy, existing["id"]),
                )
                synced.append(str(existing["name"]))
                continue
            adapter = resolve_site_adapter(raw_url, rss_url, cookie=cookie, from_moviepilot=True)
            try:
                site_id = conn.execute(
                    "INSERT INTO pt_sites(name,adapter,base_url,api_key,cookie,user_agent,priority,timeout_seconds,rss_url,icon_url,proxy,enabled,search_enabled,hit_and_run,created_at,cookie_updated_at,cookie_source) "
                    "VALUES(?,?,?,?,?,?,?,?,?,'',?,?,1,?,?,?,?)",
                    (site_name, adapter, raw_url, api_key, cookie, ua or f"AutoList/{APP_VERSION}", priority, timeout, rss_url,
                     1 if mp_proxy is None else mp_proxy,
                     1 if s.get("is_active", True) else 0, to_int(profile_for(raw_url, has_api_key=bool(api_key)).hit_and_run), utc_now(), utc_now() if cookie else None, "moviepilot" if cookie else None),
                ).lastrowid
            except sqlite3.IntegrityError:
                skipped.append(f"{site_name}（名称已存在）")
                continue
            inserted = {"id": site_id, "name": site_name, "base_url": raw_url, "cookie": cookie, "rss_url": rss_url}
            if host:
                by_host[host] = inserted
            by_name[site_name] = inserted
            synced.append(site_name)
    cc_updated, cc_note = 0, ""
    if cookiecloud_configured():
        try:
            cc_updated = len((await pull_cookiecloud("manual"))["updated"])
        except Exception as exc:
            detail = getattr(exc, "detail", None)
            cc_note = f"；CookieCloud 未更新：{sanitize_sensitive_text(detail) if isinstance(detail, str) else safe_error(exc)}"
    skipped_note = f"；跳过 {len(skipped)} 个：{'、'.join(skipped[:5])}" if skipped else ""
    message = (
        f"已从 MoviePilot 同步 {len(synced)} 个站点，其中 {cc_updated} 个站点已匹配最新 Cookie"
        f"{skipped_note}{cc_note}。已有站点的名称、优先级、启用与搜索开关保持不变；新站点按 NexusPHP 页面协议接入，建议同步后执行一次“检测全部站点”"
    )
    event_logger().info("moviepilot_sites_synced", extra={"detail": message, "total": len(synced)})
    return {"ok": True, "total": len(synced), "sites": synced, "skipped": skipped, "cookiecloud_updated": cc_updated, "message": message}
