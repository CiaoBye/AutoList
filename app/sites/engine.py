"""站点搜索与检测的入口：按档案选择解析方式，统一请求、限额与错误。"""
from __future__ import annotations
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit
import httpx
from ..config import APP_VERSION
from ..outbound import safe_request
from ..parsers import site_proxy
from ..util import to_int
from . import nexusphp, official_api_site
from .profiles import profile_for
PROBE_TITLE, PROBE_IMDB = "The Godfather", "tt0068646"
def _user_agent(site: dict[str, Any]) -> str:
    return str(site.get("user_agent") or f"AutoList/{APP_VERSION}")
async def search(site: dict[str, Any], title: str, imdb_id: str | None = None) -> list[dict[str, Any]]:
    from ..clients import _search_client
    base, api_key = str(site.get("base_url") or "").rstrip("/") + "/", str(site.get("api_key") or "").strip()
    profile, ua, proxy = profile_for(base, has_api_key=bool(api_key)), _user_agent(site), site_proxy(site)
    client = _search_client(timeout=to_int(site.get("timeout_seconds") or 30), proxy=proxy)
    label = f"站点 {site.get('name', '')} 地址"
    site_hr = bool(site["hit_and_run"]) if site.get("hit_and_run") is not None else profile.hit_and_run
    if profile.framework == "official_api":
        resp = await safe_request(client, "POST", official_api_site.search_url(base), json=official_api_site.request_body(title, imdb_id), headers={"x-api-key": api_key, "User-Agent": ua, "Content-Type": "application/json"}, label=label, proxy_mode=bool(proxy))
        resp.raise_for_status()
        torrents = official_api_site.parse_results(resp.json(), base)
        if site_hr:
            for t in torrents:
                t.hit_and_run = True
    else:
        resp = await safe_request(client, "GET", urljoin(base, profile.search_path), params=nexusphp.build_params(profile, title, imdb_id), headers={"Cookie": str(site.get("cookie") or ""), "User-Agent": ua}, label=label, proxy_mode=bool(proxy))
        resp.raise_for_status()
        nexusphp.detect_interruption(resp.url.path or "", resp.text)
        torrents = nexusphp.parse_page(resp.text, profile, base, site_hit_and_run=site_hr)
    return [t.as_candidate(site, ua) for t in torrents]
def _same_site(url: str, base: str) -> bool:
    h, bh = (urlsplit(url).hostname or "").lower(), (urlsplit(base).hostname or "").lower()
    return bool(h) and (h == bh or h.endswith("." + bh) or bh.endswith("." + h))
async def verify(site: dict[str, Any], detail_url: str | None) -> bool | None:
    return (await _details(site, detail_url))[0]
async def verify_and_refresh(site: dict[str, Any], detail_url: str | None, enclosure: str | None) -> tuple[bool | None, str | None]:
    present, html = await _details(site, detail_url)
    if not present or not nexusphp.is_signed_download(enclosure):
        return present, None
    tid = (parse_qs(urlsplit(str(enclosure)).query).get("id") or [""])[0]
    return present, nexusphp.fresh_signed_download(html or "", tid, str(site.get("base_url") or "").rstrip("/") + "/")
async def _details(site: dict[str, Any], detail_url: str | None) -> tuple[bool | None, str | None]:
    from ..clients import _search_client, reset_search_client
    base = str(site.get("base_url") or "").rstrip("/") + "/"
    if profile_for(base, has_api_key=bool(str(site.get("api_key") or "").strip())).framework != "nexusphp" or not detail_url:
        return None, None
    url = urljoin(base, detail_url)
    if not _same_site(url, base):
        return None, None
    proxy, timeout, headers, label = site_proxy(site), to_int(site.get("timeout_seconds") or 30), {"Cookie": str(site.get("cookie") or ""), "User-Agent": _user_agent(site)}, f"站点 {site.get('name', '')} 地址"
    try:
        resp = await safe_request(_search_client(timeout=timeout, proxy=proxy), "GET", url, headers=headers, label=label, proxy_mode=bool(proxy))
    except httpx.PoolTimeout:
        await reset_search_client(timeout, proxy)
        resp = await safe_request(_search_client(timeout=timeout, proxy=proxy), "GET", url, headers=headers, label=label, proxy_mode=bool(proxy))
    if nexusphp.torrent_deleted(resp.status_code, ""):
        return False, None
    resp.raise_for_status()
    nexusphp.detect_interruption(resp.url.path or "", resp.text)
    return not nexusphp.torrent_deleted(resp.status_code, resp.text), resp.text
def search_page_url(base_url: str) -> str:
    base = str(base_url or "").rstrip("/") + "/"
    return urljoin(base, profile_for(base).search_path)
async def check(site: dict[str, Any]) -> dict[str, Any]:
    results = await search(site, PROBE_TITLE, PROBE_IMDB) or await search(site, PROBE_TITLE)
    if not results:
        return {"ok": True, "empty": True, "message": f"登录正常，但搜索《{PROBE_TITLE}》没有解析到结果：站点可能不收录电影，或页面结构暂不兼容"}
    return {"ok": True, "message": f"可以搜索：《{PROBE_TITLE}》解析到 {len(results)} 条结果"}
