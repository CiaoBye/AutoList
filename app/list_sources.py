import csv
import html as html_lib
import io
import re
from typing import Any
from urllib.parse import parse_qsl, urlparse

import httpx
from defusedxml import ElementTree as ET

from .config import settings
from .outbound import safe_request

ALLOWED_HOSTS = {
    "letterboxd.com", "www.letterboxd.com", "imdb.com", "www.imdb.com",
    "mdblist.com", "www.mdblist.com", "api.mdblist.com",
    "themoviedb.org", "www.themoviedb.org", "api.themoviedb.org",
}
_SENSITIVE_QS = re.compile(r"(?:api.?key|token|passkey|secret|password|authorization)", re.I)
LETTERBOXD_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
LETTERBOXD_FILM_LINK = re.compile(r"letterboxd\.com/(?:[^/]+/)?film/([a-z0-9]+(?:-[a-z0-9]+)*)/")
_IMDB_QUERY = (
    "query ImdbList($id: ID!, $first: Int, $after: ID) { list(id: $id) { name { originalText } "
    "items(first: $first, after: $after, sort: {by: LIST_ORDER, order: ASC}) { edges { position node { "
    "absolutePosition listItem { ... on Title { id titleText { text } originalTitleText { text } "
    "releaseYear { year } titleType { id } } } } } pageInfo { hasNextPage endCursor } } } }"
)


def validate_source_url(raw_url: str) -> tuple[str, str]:
    url = raw_url.strip()
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or parsed.username or parsed.password or host not in ALLOWED_HOSTS:
        raise ValueError("仅支持 TMDB、Letterboxd、IMDb 与 MDBList 的 HTTPS 片单地址")
    if any(_SENSITIVE_QS.fullmatch(k) for k, _ in parse_qsl(parsed.query, keep_blank_values=True)):
        raise ValueError("片单地址不能包含 API Key、Token 或密码参数")
    return url, host


def parse_csv_items(content: str) -> tuple[str | None, list[dict[str, Any]]]:
    rows = list(csv.DictReader(io.StringIO(content.lstrip("\ufeff"))))
    if len(rows) > 200_000:
        raise ValueError("CSV 行数超过上限（200000 行）")
    items: list[dict[str, Any]] = []
    for idx, row in enumerate(rows, start=1):
        low = {str(k or "").strip().lower(): v for k, v in row.items()}
        pick = lambda keys, default=None: next((low[k] for k in keys if low.get(k)), default)
        title, imdb_id, tmdb_id = pick(("title", "original title", "original_title", "name")), pick(("const", "imdb id", "imdb_id", "imdb")), pick(("tmdb id", "tmdb_id", "tmdb"))
        if not title and not imdb_id and not tmdb_id:
            continue
        year, rank = pick(("year", "release year")), pick(("position", "rank", "排名"), idx)
        items.append({
            "rank_no": int(rank) if str(rank or "").isdigit() else idx, "imdb_id": str(imdb_id).strip() if imdb_id else None,
            "tmdb_id": int(tmdb_id) if str(tmdb_id or "").isdigit() else None,
            "original_title": str(title or imdb_id or f"TMDB {tmdb_id}").strip(),
            "year": int(year) if str(year or "").isdigit() else None, "chinese_title": None,
        })
    return None, items


class PlaylistSourceFetcher:
    def __init__(self) -> None:
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/138.0 Safari/537.36",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.7",
        }

    @staticmethod
    def _proxy() -> str | None:
        return settings.outbound_proxy_url if settings.tmdb_proxy_enabled and settings.outbound_proxy_url else None

    async def fetch(self, raw_url: str, limit: int = 5000) -> dict[str, Any]:
        url, host = validate_source_url(raw_url)
        limit = max(1, min(int(limit or 5000), 10000))
        for dom, fn in (("themoviedb.org", self._tmdb), ("mdblist.com", self._mdblist), ("letterboxd.com", self._letterboxd), ("imdb.com", self._imdb)):
            if dom in host:
                return await fn(url, limit)
        raise ValueError("无法识别片单来源")

    def _tmdb_auth(self) -> tuple[dict[str, str], dict[str, str]]:
        if not (key := settings.tmdb_api_key.strip()):
            raise ValueError("请先在馆务中配置 TMDB API Key")
        return ({"Authorization": f"Bearer {key}"}, {}) if (key.startswith("eyJ") or len(key) > 80) else ({}, {"api_key": key})

    async def _tmdb(self, url: str, limit: int) -> dict[str, Any]:
        path, (headers, auth), proxy = urlparse(url).path.strip("/"), self._tmdb_auth(), self._proxy()
        req_headers = {**self.headers, **headers}
        async with httpx.AsyncClient(timeout=30, proxy=proxy, follow_redirects=False) as client:
            if col := re.search(r"(?:^|/)collection/(\d+)", path):
                resp = await safe_request(client, "GET", f"https://api.themoviedb.org/3/collection/{col.group(1)}", headers=req_headers, params={**auth, "language": settings.tmdb_language}, label="TMDB 片单地址", proxy_mode=bool(proxy))
                resp.raise_for_status()
                data = resp.json()
                entries, name = data.get("parts", [])[:limit], data.get("name")
            elif lm := re.search(r"(?:^|/)list/(\d+)", path):
                entries, page, name = [], 1, None
                while len(entries) < limit:
                    resp = await safe_request(client, "GET", f"https://api.themoviedb.org/4/list/{lm.group(1)}", headers=req_headers, params={**auth, "page": page, "language": settings.tmdb_language}, label="TMDB 片单地址", proxy_mode=bool(proxy))
                    resp.raise_for_status()
                    data = resp.json()
                    name, pe = name or data.get("name"), data.get("results", [])
                    entries.extend(pe)
                    if not pe or page >= int(data.get("total_pages") or 1):
                        break
                    page += 1
                entries = entries[:limit]
            else:
                raise ValueError("TMDB 地址必须是 /list/{id} 或 /collection/{id}")
        items = [
            {"rank_no": i, "imdb_id": None, "tmdb_id": e.get("id"), "original_title": title,
             "year": int(y) if (y := str(e.get("release_date") or "")[:4]).isdigit() else None, "chinese_title": e.get("title")}
            for i, e in enumerate(entries, start=1) if e.get("media_type") in (None, "movie") and (title := e.get("original_title") or e.get("title"))
        ]
        return {"source_type": "tmdb", "source_name": name or "TMDB 片单", "source_url": url, "items": items}

    async def _mdblist(self, url: str, limit: int) -> dict[str, Any]:
        clean = url.split("?", 1)[0].rstrip("/")
        path = re.sub(r"/(?:json|items)$", "", re.sub(r"/json$", "", urlparse(clean).path.rstrip("/")))
        params: dict[str, Any] = {"limit": min(limit, 1000), "offset": 0, **({"apikey": settings.mdblist_api_key} if settings.mdblist_api_key else {})}
        proxy = self._proxy()
        async with httpx.AsyncClient(timeout=30, proxy=proxy, follow_redirects=False) as client:
            resp = await safe_request(client, "GET", f"https://api.mdblist.com{path}/items", headers=self.headers, params=params, label="MDBList 片单地址", proxy_mode=bool(proxy))
            if resp.status_code >= 400:
                resp = await safe_request(client, "GET", f"{clean}/json", headers=self.headers, params={"limit": limit, "offset": 0}, label="MDBList 片单地址", proxy_mode=bool(proxy))
            resp.raise_for_status()
            data = resp.json()
        entries = data if isinstance(data, list) else data.get("movies") or data.get("items") or []
        items = []
        for idx, e in enumerate(entries[:limit], start=1):
            ids = e.get("ids") or {}
            title, imdb_id = e.get("title") or e.get("name"), e.get("imdb_id") or ids.get("imdb")
            tmdb_id = e.get("tmdb_id") or ids.get("tmdb") or (e.get("id") if e.get("mediatype") == "movie" else None)
            if not title and not imdb_id and not tmdb_id:
                continue
            year = e.get("year") or e.get("release_year")
            items.append({"rank_no": idx, "imdb_id": imdb_id, "tmdb_id": tmdb_id, "original_title": title or imdb_id or f"TMDB {tmdb_id}", "year": int(year) if str(year or "").isdigit() else None, "chinese_title": None})
        return {"source_type": "mdblist", "source_name": "MDBList 片单", "source_url": url, "items": items}

    async def _letterboxd(self, url: str, limit: int) -> dict[str, Any]:
        segs = urlparse(url.split("?", 1)[0].rstrip("/")).path.strip("/").split("/")
        if "list" not in segs or segs.index("list") + 1 >= len(segs):
            raise ValueError("Letterboxd 地址必须是公开片单 URL")
        username, slug, all_items, seen, page, name, proxy = segs[0], segs[segs.index("list") + 1], [], set(), 1, "Letterboxd 片单", self._proxy()
        async with httpx.AsyncClient(timeout=30, follow_redirects=False, proxy=proxy) as client:
            rss = await safe_request(client, "GET", f"https://letterboxd.com/{username}/list/{slug}/rss/", headers=self.headers, label="Letterboxd 片单地址", proxy_mode=bool(proxy))
            if rss.is_success and "xml" in rss.headers.get("content-type", ""):
                try:
                    root = ET.fromstring(rss.text)
                    name = (root.findtext("./channel/title") or "").strip() or name
                    for entry in root.findall("./channel/item"):
                        tt = (entry.findtext("title") or "").strip()
                        ym, sm = re.search(r",\s*(\d{4})$", tt), LETTERBOXD_FILM_LINK.search(entry.findtext("link") or "")
                        tmdb_text = next((c.text for c in entry if c.tag.endswith("}movieId") and c.text), None)
                        if title := re.sub(r",\s*\d{4}$", "", tt).strip():
                            all_items.append({
                                "rank_no": len(all_items) + 1, "imdb_id": None, "tmdb_id": int(tmdb_text) if str(tmdb_text or "").strip().isdigit() else None,
                                "source_ref": f"letterboxd:{sm.group(1)}" if sm else None, "original_title": title, "year": int(ym.group(1)) if ym else None, "chinese_title": None,
                            })
                            if len(all_items) >= limit:
                                break
                except ET.ParseError:
                    pass
            if all_items:
                return {"source_type": "letterboxd", "source_name": name, "source_url": url, "items": all_items}
            embed_base = f"https://embed.letterboxd.com/{username}/list/{slug}"
            while len(all_items) < limit:
                resp = await safe_request(client, "GET", f"{embed_base}/" if page == 1 else f"{embed_base}/page/{page}/", headers=self.headers, label="Letterboxd 片单地址", proxy_mode=bool(proxy))
                resp.raise_for_status()
                html = resp.text
                if page == 1 and (tm := re.search(r"<title>(.*?)</title>", html, re.I | re.S)):
                    dec = html_lib.unescape(html_lib.unescape(tm.group(1)))
                    name = re.sub(r",\s*a list of films by .*?$", "", re.sub(r"\s*[•·|-]\s*Letterboxd.*$", "", re.sub(r"\s+", " ", dec)), flags=re.I).replace("\u200e", "").strip()
                cards = [
                    (sm.group(1), html_lib.unescape(html_lib.unescape(lm.group(1))))
                    for tag in re.findall(r'<div\b[^>]*\bdata-item-slug="[^"]+"[^>]*>', html, re.I)
                    if (sm := re.search(r'data-item-slug="([^"]+)"', tag, re.I)) and (lm := re.search(r'data-item-(?:full-display-name|name)="([^"]+)"', tag, re.I))
                ] or re.findall(r'data-target-link="/film/([^/]+)/"[^>]*>.*?alt="([^"]+)"', html, re.I | re.S) or [(s, s.replace("-", " ").title()) for s in re.findall(r'data-film-slug="([^"]+)"', html, re.I)]
                added = 0
                for s, label in cards:
                    if s in seen:
                        continue
                    seen.add(s)
                    ym = re.search(r"\((\d{4})\)\s*$", label)
                    all_items.append({
                        "rank_no": len(all_items) + 1, "imdb_id": None, "tmdb_id": None,
                        "source_ref": f"letterboxd:{s}" if LETTERBOXD_SLUG.fullmatch(s) else None,
                        "original_title": re.sub(r"^Poster for\s+", "", re.sub(r"\s*\(\d{4}\)\s*$", "", label), flags=re.I).strip(),
                        "year": int(ym.group(1)) if ym else None, "chinese_title": None,
                    })
                    added += 1
                    if len(all_items) >= limit:
                        break
                if added == 0 or len(all_items) >= limit or not re.search(rf"/page/{page + 1}/", html):
                    break
                page += 1
        return {"source_type": "letterboxd", "source_name": name, "source_url": url, "items": all_items}

    async def letterboxd_film_ids(self, slug: str) -> tuple[int | None, str | None]:
        if not LETTERBOXD_SLUG.fullmatch(slug):
            raise ValueError("Letterboxd 影片标识无效")
        proxy = self._proxy()
        async with httpx.AsyncClient(timeout=30, follow_redirects=False, proxy=proxy) as client:
            resp = await safe_request(client, "GET", f"https://embed.letterboxd.com/film/{slug}/", headers=self.headers, label="Letterboxd 影片地址", proxy_mode=bool(proxy))
            resp.raise_for_status()
        html = resp.text
        tt, tid, iid = re.search(r'data-tmdb-type="([a-z]+)"', html), re.search(r'data-tmdb-id="(\d+)"', html), re.search(r"imdb\.com/title/(tt\d{5,10})", html)
        return (int(tid.group(1)) if tid and (not tt or tt.group(1) == "movie") else None), (iid.group(1) if iid else None)

    async def _imdb(self, url: str, limit: int) -> dict[str, Any]:
        path = urlparse(url).path.rstrip("/")
        if lm := re.search(r"/list/(ls\d+)", path):
            list_id, name = lm.group(1), f"IMDb {lm.group(1)}"
        elif re.search(r"/user/ur\d+/watchlist", path):
            raise ValueError("IMDb Watchlist 请使用公开 List 链接或导出的 CSV；个人 Watchlist 需要登录授权")
        else:
            raise ValueError("IMDb 地址必须是公开 List 或 Watchlist")
        headers, items, cursor, proxy = {**self.headers, "Content-Type": "application/json", "x-imdb-client-name": "imdb-web-next"}, [], None, self._proxy()
        async with httpx.AsyncClient(timeout=30, proxy=proxy, follow_redirects=False) as client:
            while len(items) < limit:
                resp = await safe_request(client, "POST", "https://api.graphql.imdb.com/", headers=headers, json={"query": _IMDB_QUERY, "variables": {"id": list_id, "first": min(250, limit - len(items)), "after": cursor}}, label="IMDb 片单地址", proxy_mode=bool(proxy))
                resp.raise_for_status()
                payload = resp.json()
                if payload.get("errors"):
                    raise ValueError(payload["errors"][0].get("message") or "IMDb GraphQL 解析失败")
                ldata = (payload.get("data") or {}).get("list") or {}
                name, conn = ((ldata.get("name") or {}).get("originalText") or name).strip(), ldata.get("items") or {}
                for edge in conn.get("edges") or []:
                    title = (edge.get("node") or {}).get("listItem") or {}
                    if (title.get("titleType") or {}).get("id") in ("movie", "tvMovie") and (disp := (title.get("originalTitleText") or title.get("titleText") or {}).get("text")):
                        items.append({"rank_no": len(items) + 1, "imdb_id": title.get("id"), "tmdb_id": None, "original_title": disp, "year": (title.get("releaseYear") or {}).get("year"), "chinese_title": None})
                pi = conn.get("pageInfo") or {}
                cursor = pi.get("endCursor")
                if not pi.get("hasNextPage") or not cursor:
                    break
        if not items:
            raise ValueError("IMDb 公开片单没有返回电影条目")
        return {"source_type": "imdb", "source_name": name, "source_url": url, "items": items[:limit]}
