"""站点接入的底层客户端：Torznab、RSS、M-Team、NexusPHP。"""

from __future__ import annotations

import base64
import html
import json
import re
from typing import Any
from urllib.parse import urljoin, urlparse, urlunparse

import httpx
from defusedxml import ElementTree

from ..config import APP_VERSION, settings
from ..outbound import safe_request
from ..parsers import AccountTableParser, human_size_bytes, numeric_value, site_proxy
from ..util import to_int
from ._pool import _search_client

_STOP_LABELS = (
    "上传量", "上傳量", "uploaded", "下载量", "下載量", "downloaded", "分享率", "比率", "ratio",
    "魔力值", "魔力豆", "魔力", "积分", "bonus", "当前活动", "當前活動", "做种数", "做種數", "seeding",
    "邀请", "邀請", "捐赠", "捐贈", "用户组", "用戶組", "可连接", "可連接", "连接数", "連接數", "上传排行", "上傳排行",
)
_STOP_PAT = "|".join(re.escape(x) for x in _STOP_LABELS)
_STRIP_SCRIPT_RE = re.compile(r"(?is)<(script|style)[^>]*>.*?</\1>")
_STRIP_TAG_RE = re.compile(r"<[^>]+>")


def _plain_html(text: str) -> str:
    return " ".join(html.unescape(_STRIP_TAG_RE.sub(" ", _STRIP_SCRIPT_RE.sub(" ", text))).split())


class TorznabClient:
    async def search(self, site: dict[str, Any], title: str, imdb_id: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"t": "movie", "q": title, "apikey": site.get("api_key", "")}
        if imdb_id:
            params["imdbid"] = imdb_id.removeprefix("tt")
        proxy = site_proxy(site)
        resp = await safe_request(_search_client(settings.mp_timeout_seconds, proxy), "GET", site["base_url"], params=params, label=f"站点 {site.get('name', '')} 地址", proxy_mode=bool(proxy))
        resp.raise_for_status()
        results: list[dict[str, Any]] = []
        for item in ElementTree.fromstring(resp.content).findall(".//item"):
            attrs = {n.attrib.get("name"): n.attrib.get("value") for n in item if n.tag.endswith("attr")}
            enc = item.find("enclosure")
            results.append({
                "title": item.findtext("title") or "未知资源", "site_name": site["name"],
                "enclosure": enc.attrib.get("url") if enc is not None else item.findtext("link"),
                "size": to_int(attrs.get("size") or item.findtext("size") or 0), "seeders": to_int(attrs.get("seeders") or 0),
                "publish_time": item.findtext("pubDate"), "detail_url": item.findtext("link"), "labels": [],
            })
        return results


class RSSClient:
    async def search(self, site: dict[str, Any], title: str, imdb_id: str | None = None) -> list[dict[str, Any]]:
        feed_url = str(site.get("rss_url") or "").strip()
        if not feed_url:
            raise RuntimeError("站点未配置 RSS 地址")
        headers = {"User-Agent": str(site.get("user_agent") or "AutoList")}
        if site.get("cookie"):
            headers["Cookie"] = str(site["cookie"])
        proxy = site_proxy(site)
        async with httpx.AsyncClient(timeout=to_int(site.get("timeout_seconds") or 30), follow_redirects=False, proxy=proxy) as client:
            resp = await safe_request(client, "GET", feed_url, headers=headers, label=f"站点 {site.get('name', '')} RSS 地址", proxy_mode=bool(proxy))
            resp.raise_for_status()
        root = ElementTree.fromstring(resp.content)
        tokens = {t for t in re.sub(r"[^a-z0-9]+", " ", title.lower()).split() if len(t) > 2}
        results: list[dict[str, Any]] = []
        for item in root.findall(".//item") + root.findall(".//{*}entry"):
            t_title = (item.findtext("title") or item.findtext("{*}title") or "").strip()
            hay = t_title.lower()
            if tokens and not (imdb_id and imdb_id.lower() in hay) and not tokens.issubset(set(re.sub(r"[^a-z0-9]+", " ", hay).split())):
                continue
            enc = item.find("enclosure")
            if enc is None:
                enc = item.find("{*}enclosure")
            link = enc.attrib.get("url") if enc is not None else item.findtext("link")
            if not link:
                alink = item.find("{*}link")
                link = alink.attrib.get("href") if alink is not None else None
            if not link:
                continue
            results.append({
                "title": t_title or "未知资源", "site_name": site["name"], "enclosure": link,
                "size": to_int((enc.attrib.get("length") if enc is not None else "0") or 0), "seeders": 0,
                "publish_time": item.findtext("pubDate") or item.findtext("{*}published") or item.findtext("{*}updated"),
                "labels": [], "site_cookie": site.get("cookie") or "", "site_ua": headers["User-Agent"],
            })
        return results

    async def check(self, site: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "message": f"RSS 可用，当前匹配 {len(await self.search(site, 'AutoListConnectionProbe'))} 条探测结果"}


class MTeamClient:
    @staticmethod
    def api_base(site: dict[str, Any]) -> str:
        parsed = urlparse(str(site.get("base_url") or ""))
        parts = parsed.hostname.split(".") if parsed.hostname else []
        if parts:
            parts[0] = "api"
        host = ".".join(parts) + (f":{parsed.port}" if parsed.port else "")
        return urlunparse((parsed.scheme or "https", host, "", "", "", "")).rstrip("/")

    @staticmethod
    def headers(site: dict[str, Any]) -> dict[str, str]:
        return {"x-api-key": str(site.get("api_key") or ""), "Origin": str(site.get("base_url") or "").rstrip("/"), "User-Agent": str(site.get("user_agent") or f"AutoList/{APP_VERSION}")}

    @staticmethod
    def _require_success(body: dict[str, Any], action: str) -> None:
        code, msg = body.get("code"), str(body.get("message") or "").strip()
        if not (str(code) == "0" if code is not None else msg.upper() == "SUCCESS"):
            raise RuntimeError(msg or f"M-Team {action}失败")

    @staticmethod
    def _discount_parts(discount: str) -> tuple[float, bool]:
        val = str(discount or "").strip().upper()
        double_up = val.startswith("_2X")
        val = val.removeprefix("_2X").lstrip("_")
        if val == "FREE":
            return 0.0, double_up
        m = re.fullmatch(r"PERCENT_(\d+)", val)
        return (min(0.95, max(0.05, to_int(m.group(1)) / 100)) if m else 1.0), double_up

    @classmethod
    def _discount_factor(cls, discount: str) -> float:
        return cls._discount_parts(discount)[0]

    def _parse_row(self, row: dict[str, Any], site: dict[str, Any]) -> dict[str, Any]:
        status = row.get("status") or {}
        discount = (status.get("promotionRule") or {}).get("discount") or ("FREE" if status.get("mallSingleFree") else status.get("discount")) or "NORMAL"
        factor, double_up = self._discount_parts(discount)
        labels = list(row.get("labelsNew") or [])
        if factor == 0:
            labels.insert(0, "FREE")
        elif factor < 1:
            labels.insert(0, f"{to_int(factor * 100)}%")
        if double_up:
            labels.insert(0, "2X")
        opts = {"method": "post", "cookie": False, "params": {"id": str(row.get("id"))}, "header": {**self.headers(site), "Content-Type": "multipart/form-data"}, "result": "data"}
        enc = base64.b64encode(json.dumps(opts).encode()).decode()
        pub = next((row.get(k) for k in ("createTime", "addedAt", "publishTime", "createdTime", "pubDate") if row.get(k) not in (None, "")), None)
        durl = next((row.get(k) for k in ("detailUrl", "torrentUrl", "url", "link") if row.get(k) not in (None, "")), None)
        if not durl and row.get("id") is not None:
            durl = f"{self.api_base(site)}/details.php?id={row.get('id')}"
        return {
            "title": row.get("name") or "未知资源", "description": row.get("smallDescr"), "site_name": site["name"],
            "size": to_int(row.get("size") or 0), "seeders": to_int(status.get("seeders") or 0), "leechers": to_int(status.get("leechers") or 0),
            "enclosure": f"[{enc}]{self.api_base(site)}/api/torrent/genDlToken", "labels": labels, "volume_factor": factor,
            "site_ua": site.get("user_agent") or f"AutoList/{APP_VERSION}", "publish_time": pub, "detail_url": durl,
        }

    async def search(self, site: dict[str, Any], title: str, imdb_id: str | None = None) -> list[dict[str, Any]]:
        kw = f"https://www.imdb.com/title/{imdb_id}/" if imdb_id else title
        proxy = site_proxy(site)
        client = _search_client(timeout=to_int(site.get("timeout_seconds") or 30), proxy=proxy)
        rows: list[dict[str, Any]] = []
        for page in range(1, 6):
            resp = await safe_request(client, "POST", f"{self.api_base(site)}/api/torrent/search", headers=self.headers(site), json={"pageNumber": page, "pageSize": 100, "mode": "normal", "keyword": kw}, label=f"站点 {site.get('name', '')} API 地址", proxy_mode=bool(proxy))
            resp.raise_for_status()
            body = resp.json()
            self._require_success(body, "API 搜索")
            data = body.get("data") or {}
            page_rows = data.get("data") or []
            rows.extend(page_rows)
            if len(page_rows) < 100 or page >= to_int(data.get("totalPages") or 1):
                break
        return [self._parse_row(r, site) for r in rows]

    async def check(self, site: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "message": f"API 可用，探测返回 {len(await self.search(site, 'AutoListConnectionProbe'))} 条"}

    async def account_stats(self, site: dict[str, Any]) -> dict[str, Any]:
        proxy = site_proxy(site)
        resp = await safe_request(_search_client(to_int(site.get("timeout_seconds") or 30), proxy), "POST", f"{self.api_base(site)}/api/member/profile", headers=self.headers(site), json={}, label=f"站点 {site.get('name', '')} API 地址", proxy_mode=bool(proxy))
        resp.raise_for_status()
        body = resp.json()
        self._require_success(body, "账户统计请求")
        source = body.get("data") or {}

        def find(keys: set[str], value: Any = source) -> Any:
            if isinstance(value, dict):
                for k, v in value.items():
                    if str(k).casefold() in keys and v not in (None, ""):
                        return v
                for v in value.values():
                    if (f := find(keys, v)) not in (None, ""):
                        return f
            elif isinstance(value, list):
                for v in value:
                    if (f := find(keys, v)) not in (None, ""):
                        return f
            return None

        up, down = human_size_bytes(find({"uploaded", "upload", "uploadamount"})), human_size_bytes(find({"downloaded", "download", "downloadamount"}))
        if up is None or down is None:
            raise RuntimeError("M-Team 返回数据中未找到上传量或下载量")
        return {
            "uploaded": up, "downloaded": down, "ratio": numeric_value(find({"ratio", "sharerate", "share_ratio"})),
            "bonus": numeric_value(find({"bonus", "bonuspoints", "bonus_point"})),
            "seeding": to_int(numeric_value(find({"seeding", "seedcount", "seed_count"})) or 0),
        }


class NexusPHPClient:
    _BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"

    async def search(self, site: dict[str, Any], title: str, imdb_id: str | None = None) -> list[dict[str, Any]]:
        from ..sites import search
        return await search(site, title, imdb_id)

    async def check(self, site: dict[str, Any]) -> dict[str, Any]:
        from ..sites import check
        return await check(site)

    @staticmethod
    def _banner_stats(text: str) -> dict[str, Any] | None:
        home_text = _plain_html(text)

        def val(labels: tuple[str, ...]) -> str | None:
            pat = "|".join(re.escape(x) for x in labels)
            m = re.search(rf"(?:{pat})(?=[\s:：\[])\s*[:：]?\s*([^\s][^<]{{0,60}}?)(?=\s*(?:{_STOP_PAT})\s*[:：\[]?|\s*$)", home_text, re.I)
            return m.group(1).strip() if m else None

        up, down = human_size_bytes(val(("上传量", "上傳量", "uploaded"))), human_size_bytes(val(("下载量", "下載量", "downloaded")))
        if up is None or down is None:
            return None
        return {
            "uploaded": up, "downloaded": down, "ratio": numeric_value(val(("分享率", "比率", "ratio"))),
            "bonus": numeric_value(val(("魔力值", "魔力豆", "魔力", "积分", "bonus"))),
            "seeding": to_int(numeric_value(val(("当前活动", "當前活動", "做种数", "做種數", "seeding"))) or 0),
        }

    @staticmethod
    def _tnode_stats(data: dict[str, Any]) -> dict[str, Any] | None:
        up, down = to_int(data.get("upload") or 0), to_int(data.get("download") or 0)
        if not up and not down:
            return None
        return {"uploaded": up, "downloaded": down, "ratio": (up / down) if down > 0 else None, "bonus": numeric_value(data.get("bonus")), "seeding": to_int(data.get("seeding") or 0)}

    async def account_stats(self, site: dict[str, Any]) -> dict[str, Any]:
        base = str(site.get("base_url") or "").rstrip("/") + "/"
        headers = {"Cookie": str(site.get("cookie") or ""), "User-Agent": str(site.get("user_agent") or self._BROWSER_UA)}
        proxy = site_proxy(site)
        client = _search_client(timeout=to_int(site.get("timeout_seconds") or 30), proxy=proxy)
        label = f"站点 {site.get('name', '')} 地址"
        home = await safe_request(client, "GET", base, headers=headers, label=label, proxy_mode=bool(proxy))
        home.raise_for_status()
        if banner := self._banner_stats(home.text):
            return banner
        if csrf := re.search(r'<meta name="x-csrf-token" content="([^"]+)"', home.text):
            info = await safe_request(client, "GET", urljoin(base, "api/user/getInfo"), headers={**headers, "x-csrf-token": csrf.group(1), "X-Requested-With": "XMLHttpRequest", "Referer": base}, label=label, proxy_mode=bool(proxy))
            info.raise_for_status()
            try:
                data = info.json().get("data") or {}
            except ValueError:
                data = {}
            if tnode := self._tnode_stats(data):
                return tnode
        ulink = re.search(r"""href=["']([^"']*userdetails\.php\?[^"']*\bid=\d+[^"']*)["']""", home.text, re.I)
        details = await safe_request(client, "GET", urljoin(base, html.unescape(ulink.group(1))) if ulink else urljoin(base, "userdetails.php"), headers=headers, label=label, proxy_mode=bool(proxy))
        details.raise_for_status()
        parser = AccountTableParser()
        parser.feed(details.text)
        values = {k: row[i + 1] for row in parser.rows for i, cell in enumerate(row[:-1]) if (k := re.sub(r"[\s:：]+", "", cell).casefold())}
        page_text = _plain_html(details.text)

        def match_value(labels: tuple[str, ...]) -> str | None:
            if tv := next((v for lbl, v in values.items() if any(k in lbl for k in labels)), None):
                return tv
            pat = "|".join(re.escape(x) for x in labels)
            for rx in (rf"(?:{pat})\s*[:：]\s*([\d][\d.,]*(?:\s*[TGMK]i?B)?)(?=\s|$)", rf"([\d][\d.,]*(?:\s*[TGMK]i?B)?)\s+(?:{pat})(?=\s|$)", rf"(?:{pat})\s+([\d][\d.,]*(?:\s*[TGMK]i?B)?)(?=\s|$)"):
                if m := re.search(rx, page_text, re.I):
                    return m.group(1)
            return None

        up, down = human_size_bytes(match_value(("上传量", "上傳量", "uploaded"))), human_size_bytes(match_value(("下载量", "下載量", "downloaded")))
        if up is None or down is None:
            raise RuntimeError("站点账户页未找到上传量或下载量，请检查 Cookie 与 User-Agent")
        return {
            "uploaded": up, "downloaded": down, "ratio": numeric_value(match_value(("分享率", "比率", "ratio"))),
            "bonus": numeric_value(match_value(("魔力值", "魔力", "积分", "bonus"))),
            "seeding": to_int(numeric_value(match_value(("做种数", "seeding", "seedcount"))) or 0),
        }

    @staticmethod
    def _looks_like_login_page(response: httpx.Response) -> bool:
        if (response.url.path or "").lower().endswith(("/login.php", "/takelogin.php")):
            return True
        text = response.text[:200_000]
        return bool(re.search(r"<input[^>]+(?:name|type)=[\"'](?:password|passwd)[\"']", text, re.I)) and (
            bool(re.search(r"<input[^>]+name=[\"'](?:username|user|uid)[\"']", text, re.I))
            or bool(re.search(r"<form[^>]+action=[\"'][^\"']*(?:take)?login\.php", text, re.I))
        )
